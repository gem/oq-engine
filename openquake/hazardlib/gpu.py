# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2026 GEM Foundation
#
# OpenQuake is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# OpenQuake is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with OpenQuake.  If not, see <http://www.gnu.org/licenses/>.
"""
Optional computation of the rates of exceedance on a GPU.

For the regular GSIMs and the parametric ruptures the classical calculator
computes the PoEs of each context with ``truncnorm.compute_poes`` and then
adds ``rate * PoE * itime`` to the rates of the site of the context with
``map_array.update_pmap_r``. Here the two operations are fused in a single
GPU kernel: the means and standard deviations of a chunk of contexts are
sent to the GPU, where the PoEs are computed and added with atomic
operations to a copy of the rates map, which stays on the GPU until the
end of the task (see ``attach`` and ``detach``). Only the means and
stddevs travel to the GPU and only the final rates travel back: copying
the PoEs back would cost more than computing them on the CPU.

The GPU is accessed with wgpu (WebGPU on top of Vulkan, Metal or
DirectX 12), an optional dependency (``pip install wgpu``). The feature
is enabled by the environment variable OQ_GPU=1 and requires a GPU
supporting atomic additions of 32 bit floats (shader-float32-atomic).
The kernels are submitted asynchronously, so the GPU computes the PoEs of
a chunk while the CPU computes the means and stddevs of the next one.

The PoEs are computed in float32 using erfc, so that the small PoEs of the
tail keep their relative precision; the absolute error with respect to
the float64 computation is ~2e-7. The order of the atomic additions is
not deterministic, so the rates can change in the last digits from run
to run.
"""
import os
import logging
import numpy
from openquake.hazardlib.truncnorm import get_tmax
try:
    import wgpu
except ImportError:
    wgpu = None

F32 = numpy.float32
U32 = numpy.uint32
WG = 256  # threads per workgroup, as in the shader
MAX_GROUPS = 32768  # workgroups in the x dimension of a dispatch

# One thread per (context, level, gsim), with the gsim varying fastest, so
# that the threads of a context add to contiguous elements of the rates
# map of shape (N, L, G). The means and stddevs have shape (2, G, M, n).
# erfc is computed with the approximation of Numerical Recipes (erfcc),
# with relative error < 1.2e-7, since WGSL has no erfc.
SHADER = '''
struct Params { G: u32, M: u32, N: u32, L1: u32,
                tmax: f32, q: f32, invz: f32, stride: u32 }
@group(0) @binding(0) var<uniform> p: Params;
@group(0) @binding(1) var<storage, read> ms: array<f32>;
@group(0) @binding(2) var<storage, read> ll: array<f32>;
@group(0) @binding(3) var<storage, read> wmask: array<f32>;
@group(0) @binding(4) var<storage, read> sidx: array<u32>;
@group(0) @binding(5) var<storage, read> rate: array<f32>;
@group(0) @binding(6) var<storage, read_write> acc: array<atomic<f32>>;

fn erfc_(x: f32) -> f32 {
  let z = abs(x);
  let t = 1.0 / (1.0 + 0.5 * z);
  let r = t * exp(-z * z - 1.26551223 + t * (1.00002368 + t * (0.37409196 +
      t * (0.09678418 + t * (-0.18628806 + t * (0.27886807 + t * (
      -1.13520398 + t * (1.48851587 + t * (-0.82215223 +
      t * 0.17087277)))))))));
  return select(2.0 - r, r, x >= 0.0);
}

@compute @workgroup_size(256)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let i = gid.x + gid.y * p.stride;
  let ML = p.M * p.L1;
  if (i >= p.N * ML * p.G) { return; }
  let g = i % p.G;
  let j = i / p.G;
  let ml = j % ML;
  let n = j / ML;
  let m = ml / p.L1;
  let gm = g * p.M + m;
  if (wmask[gm] == 0.0) { return; }
  let k = gm * p.N + n;
  let x = (ll[ml] - ms[k]) / ms[p.G * p.M * p.N + k];
  if (x > p.tmax) { return; }
  let poe = clamp((0.5 * erfc_(x * 0.70710678) - p.q) * p.invz, 0.0, 1.0);
  if (poe > 0.0) {
    atomicAdd(&acc[(sidx[n] * ML + ml) * p.G + g], rate[n] * poe);
  }
}
'''

# names of the input buffers, in the order of the bindings 1..5
INPUTS = ('ms', 'll', 'wmask', 'sidx', 'rate')


class GpuRates(object):
    """
    Fused computation of the PoEs and of the rates on a GPU; there is a
    single instance per process, see get_gpu_rates
    """
    def __init__(self):
        adapter = wgpu.gpu.request_adapter_sync(
            power_preference='high-performance')
        if 'shader-float32-atomic' not in adapter.features:
            raise RuntimeError('%s does not support float32 atomics' %
                               adapter.info['device'])
        lim = adapter.limits
        self.max_bytes = min(lim['max-storage-buffer-binding-size'],
                             lim['max-buffer-size'])
        self.device = adapter.request_device_sync(
            required_features=['shader-float32-atomic'],
            required_limits={'max-storage-buffer-binding-size': self.max_bytes,
                             'max-buffer-size': self.max_bytes})
        self.name = adapter.info['device']
        module = self.device.create_shader_module(code=SHADER)
        self.pipeline = self.device.create_compute_pipeline(
            layout='auto', compute={'module': module, 'entry_point': 'main'})
        usage = wgpu.BufferUsage
        self.params = self.device.create_buffer(
            size=32, usage=usage.UNIFORM | usage.COPY_DST)
        self.inputs = {}  # name -> buffer, grown when needed

    # write an array into the input buffer with the given name, replacing
    # it with a larger buffer if needed; the writes are ordered with the
    # submitted kernels, so a buffer can be reused while the GPU is busy
    def _write(self, name, arr):
        buf = self.inputs.get(name)
        if buf is None or buf.size < arr.nbytes:
            usage = wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_DST
            size = max(arr.nbytes * 2, 256)
            buf = self.inputs[name] = self.device.create_buffer(
                size=size, usage=usage)
        self.device.queue.write_buffer(buf, 0, arr)

    def new_acc(self, nbytes):
        """
        :returns: a zero-initialized GPU buffer with the given size
        """
        usage = wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC
        return self.device.create_buffer(size=nbytes, usage=usage)

    def update(self, acc, mean_stds, ll, phi_b, wmask, sidxs, rates):
        """
        Submit the kernel adding rate * PoE to the accumulator

        :param acc: a buffer returned by new_acc for a map of shape (N, L, G)
        :param mean_stds: an array of shape (2+, G, M, n)
        :param ll: the logarithms of the levels, of shape (M, L1)
        :param phi_b: ndtr(truncation_level)
        :param wmask: an array of shape (G, M) with 0 for the PoEs to skip
        :param sidxs: the indices in the rates map of the n contexts
        :param rates: the rates of the n contexts, multiplied by itime
        """
        _, G, M, N = mean_stds.shape
        L1 = ll.shape[1]
        ngroups = -(-N * M * L1 * G // WG)
        gx = min(ngroups, MAX_GROUPS)
        gy = -(-ngroups // gx)
        params = (numpy.array([G, M, N, L1], U32).tobytes() +
                  numpy.array([get_tmax(phi_b), 1. - phi_b,
                               1. / (2 * phi_b - 1)], F32).tobytes() +
                  U32(gx * WG).tobytes())
        self.device.queue.write_buffer(self.params, 0, params)
        for name, arr in zip(INPUTS, (mean_stds[:2], ll, wmask,
                                      sidxs, rates)):
            dt = U32 if name == 'sidx' else F32
            self._write(name, numpy.ascontiguousarray(arr, dt))
        buffers = [self.params] + [self.inputs[n] for n in INPUTS] + [acc]
        bgroup = self.device.create_bind_group(
            layout=self.pipeline.get_bind_group_layout(0),
            entries=[{'binding': b, 'resource': {'buffer': buf}}
                     for b, buf in enumerate(buffers)])
        enc = self.device.create_command_encoder()
        cpass = enc.begin_compute_pass()
        cpass.set_pipeline(self.pipeline)
        cpass.set_bind_group(0, bgroup)
        cpass.dispatch_workgroups(gx, gy)
        cpass.end()
        self.device.queue.submit([enc.finish()])

    def read(self, acc):
        """
        Wait for the kernels and return the content of the accumulator
        as an array of float32
        """
        return numpy.frombuffer(self.device.queue.read_buffer(acc), F32)


# one entry per process: a GpuRates instance or None if the GPU is not
# available; keyed by pid since the forked workers cannot use the device
# of the parent
_GPU = {}


def get_gpu_rates():
    """
    :returns: the GpuRates instance of the process if OQ_GPU is set and
              the GPU is usable, otherwise None
    """
    if not os.environ.get('OQ_GPU'):
        return None
    pid = os.getpid()
    if pid not in _GPU:
        if wgpu is None:
            logging.warning('OQ_GPU is set but wgpu is not installed')
            _GPU[pid] = None
        else:
            try:
                _GPU[pid] = GpuRates()
            except Exception as exc:
                logging.warning('Cannot use the GPU: %s', exc)
                _GPU[pid] = None
    return _GPU[pid]


def attach(pmap):
    """
    Attach a GPU accumulator to a rates map of shape (N, L, G), if the GPU
    is enabled and the map fits in a GPU buffer; ContextMaker.update uses
    the accumulator when present
    """
    gpu = get_gpu_rates()
    if gpu is not None and pmap.rates and pmap.array.nbytes <= gpu.max_bytes:
        pmap.gpu_acc = gpu.new_acc(pmap.array.nbytes)


def detach(pmap):
    """
    Add the rates accumulated on the GPU to the map and remove the
    accumulator, which cannot be pickled
    """
    acc = pmap.__dict__.pop('gpu_acc', None)
    if acc is not None:
        pmap.array += get_gpu_rates().read(acc).reshape(pmap.array.shape)
        acc.destroy()
