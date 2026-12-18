(slurm)=

# Running on a SLURM cluster (experimental)

Most HPC clusters support a scheduler called SLURM (
Simple Linux Utility for Resource Management). The OpenQuake engine
is able to transparently interface with SLURM, thus making it possible
to run a single calculation over multiple nodes of the cluster.

## Running OpenQuake calculations with SLURM

Let's consider a user with ssh access to a SLURM cluster. The only
thing the user has to do after logging in is to load the openquake
libraries with the command
```
$ module load openquake
```
Then running a calculation is quite trivial. The user has two choices:
to run the calculation on a single node with the command
```
$ oq engine --run job.ini
```
or running the calculation on multiple nodes with a command like
```
$ oq engine --run job.ini --nodes=4
```
which will split the calculation over 4 nodes. Clearly, there are
limitations on the number of available nodes, so if you set a number
of nodes which is too large you can have one of the following:

1. an error "You can use at most N nodes", where N depends on the
   configuration chosen by your system administrator and can be inferred from
   the parameters in the openquake.cfg file as `max_cores / num_cores`;
   for instance for `max_cores=1024` and `num_cores=128` you would have `N=8`

2. a non-starting calculation, forever waiting for resources that
   cannot be allocated; you can see if you are in this situation
   by giving the command `$ squeue -u $USER` and looking at the reason
   why the nodelist is not being allocated (check for `AssocMaxCpuPerJobLimit`)

3. a non-starting calculation, waiting for resources which *can* be allocated,
   it is just a matter of waiting; in this case the reason will be
   `Resources` (waiting for resources to become available) or `Priority`
   (queued behind a higher priority job).

If you are stuck in situation 2 you must kill the
SLURM job with the command `scancel JOBID` (JOBID is listed by the
command `$ squeue -u $USER`). If you are stuck in situation 3 for a long
time it can be better to kill the job and
then relaunch the calculation, this time asking for fewer nodes.

## Running out of quota

The engine will store the calculation files in `shared_dir`,
which must be specified in the configuration file and
must be located on a filesystem accessible to all machines of the cluster.
We suggest to periodically purge old calculations, once the results have
been exported.

## Shared directory and network

The compute nodes must be able to write to the `shared_dir`: each node
appends its hostname to the file `calc_<id>/hostcores` in the `oqdata`
directory of the calculation, and the master reads that file to find the
nodes to use. The `shared_dir` must therefore be mounted read-write on all
the nodes, unlike the read-only mounts recommended for the ZeroMQ workers
in the [cluster page](cluster.md).

The nodes exchange signed Python pickles over ZeroMQ. Signing protects
against messages from hosts without the shared key, but it does not encrypt
the messages or prevent replay. Restrict port 1909 on the compute nodes and
the receiver ports on the master (1912-1930 by default) to cluster nodes,
using a firewall or a dedicated internal network, as described in the
[cluster page](cluster.md).
All the nodes must run the same release of the engine, i.e. the same module.

## Installing on HPC

This section is for the administrators of the HPC cluster. In the
following, `3.XX` stands for the number of the engine version to install.
The current documentation was written for engine 3.27.

Here are the installations instructions to create modules for
engine 3.XX assuming you have python3.13 installed as modules.

We recommend choosing a base path for openquake and then installing 
the different versions using the release number, in our example /apps/openquake/3.XX.
This will create different modules for different releases

Make a user installation with the `install.py` script, which creates the
virtualenv and installs the engine with all its dependencies: do not install
the requirements or the engine with `pip` by hand.

```
# module load python/3.13
# mkdir /apps/openquake
# curl -L -O https://github.com/gem/oq-engine/raw/engine-3.27/install.py
# python3.13 install.py user --venv /apps/openquake/3.27 --version=engine-3.27
```
```
Then you have to define the module file. In our cluster it is located in
`/apps/Modules/modulefiles/openquake/3.XX`, please use the appropriate
location for your cluster. The content of the file should be the following:
```
#%Module1.0
##
proc ModulesHelp { } {

  puts stderr "\tOpenQuake - loads the OpenQuake environment"
  puts stderr "\n\tThis will add OpenQuake to your PATH environment variable."
}

module-whatis   "loads the OpenQuake 3.XX environment"

set     version         3.XX
set     root    /apps/openquake/3.XX

prepend-path    LD_LIBRARY_PATH $root/lib64
prepend-path    MANPATH         $root/share/man
prepend-path    PATH            $root/bin
prepend-path    PKG_CONFIG_PATH $root/lib64/pkgconfig
prepend-path    XDG_DATA_DIRS   $root/share
```
After installing the engine, the sysadmin has to create the file
`/apps/openquake/3.XX/openquake.cfg` (`install.py` does not create it for
user installations) and set a few parameters:
```
[distribution]
oq_distribute = slurm
num_cores = 128
max_cores = 1024
slurm_time = 12:00:00
submit_cmd = sbatch --account=myaccount oq run

[directory]
shared_dir = /home
```
Jobs are serialized: each user will have at most one job running at a time. Each user has its own database, by default `~/oqdata/db.sqlite3` (the
`dbfile` key of the `[server]` section of `openquake.cfg`). The database will be created automatically the first time the user runs a calculation, or manually with the command `oq engine --upgrade-db`.
