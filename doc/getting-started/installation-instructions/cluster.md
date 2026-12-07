(cluster)=

# Running on multiple nodes (cluster/zmq)

If you have a HPC cluster using the SLURM scheduler you are on the wrong
page and you should [go here](slurm.md) instead. This page documents how to
run the engine on a bare cluster of Linux machine without any scheduler.

## Pre-requisites

### Shared filesystem

OpenQuake 2.4 introduced the concept of _shared directory_ (aka _shared_dir_). This _shared directory_ allows the workers to read directly from the master's filesystem, thus increasing scalability and performance; starting with OpenQuake 3.3 this feature is **mandatory** on a multi-node deployment.

The _shared directory_ must be exported from the master node to the workers via a _POSIX_ compliant filesystem (**NFSv4** is higly recommended). The export may be (and _should_ be) exported and/or mounted as **read-only** by the workers.

Starting from OpenQuake 2.3 the software and all its libraries are located in `/opt/openquake`. Also that folder must be exported from the master node to the workers.

As soon as the shared export is in place, the `shared_dir` config parameter in `openquake.cfg` must be configured to point to the path of the exported dir on the _master_ node. The export must be mounted on each _worker_ node at the same absolute path: the workers open the files at the paths sent by the master, so a different mount point makes the calculation fail.

```
[directory]
# the base directory containing the <user>/oqdata directories:
# if set, it should be on a shared filesystem; this is **mandatory** on a multi-node cluster
# if not set, the oqdata directories go into $HOME/oqdata,
# unless the user sets his own OQ_DATADIR variable
shared_dir = /home
```
It is recommended to set as shared dir the `/home` folder: in such case `oqdata` will have the default path `/home/<user>/oqdata` and setgid is not required. Please note that the `openquake` user on workers still needs to get access to the `oqdata` content, so make sure that permission are properly set (`traverse` on the user home and `read` access to oqdata).

When `shared_dir` is set to a different value, the `oqdata` folders will be stored under `$shared_dir/<user>/oqdata` instead of `/home/<user>/oqdata`. See the comment in the `openquake.cfg` for further information.
You need then to give `RWX` permission to the `shared_dir` on _master_ to the `openquake` group (which is usually created by packages) and add all the cluster users to the `openquake` group. For example:

```bash
$ mkdir /oq_shared
$ chown openquake.openquake /oq_shared
# Enable setgid on the tree
$ chmod 2770 /oq_shared
```

On the workers the _shared_dir_ should be mounted as the `openquake` user too

```
[directory]
shared_dir = /oq_shared
```

It is not necessary to configure `openquake.cfg` for `/opt/openquake/venv`

### Network and security considerations

The messages between the **master node** and the **worker nodes** are
Python pickles signed with a shared key. The signature is checked before
unpickling, so a host without the key cannot submit arbitrary messages.
Keep the key secret: a host with the key can send messages that execute
code on the master or workers.

Signing does not encrypt messages or prevent replay of captured messages.
The master and workers should therefore be isolated from the external
network using a dedicated internal network or a firewall that allows the
ZeroMQ ports only from cluster nodes. This also limits exposure to unwanted
connections. The WebUI is meant to be used internally and should not face
the public directly.

The following ports must be open on the **master node**:

* 1912-1930 for ZeroMQ receivers (the default of `receiver_ports`)
* 8800 for the API/WebUI (optional)

The following port must be open on the **workers node**:

* 1909 for the ZeroMQ workerpools

The **master node** and the **worker nodes** must be able to
communicate on the specified ports.

Moreover the user `openquake` on the master must be able to access the
workers via ssh. This means that you have to generate and copy the
ssh keys properly, and the first time you must connect to the workers
manually. Then the engine will be able to start and stop zworker
processes at each new calculation.

### Storage requirements

Storage requirements depend a lot on the type of calculations you want
to run. On a worker node you will need just the space for the
operating system, the logs and the OpenQuake installation: less than
20GB are usually enough. Workers can be also diskless (using iSCSI or
NFS for example).

On the master node you will also need space for:

- the **shared_dir** directory (usually located under `/home`): it contains the calculations datastore (`hdf5` files located in the `oqdata` folder)
- the OpenQuake database (located under `/opt/openquake/oqdata/`): it contains only logs and metadata, the expected size is tens of megabyte
- the temporary folder (`/tmp`). A different temporary folder can be customized via the `openquake.cfg`

On large installations we strongly suggest to create a separate partition for `/home`.

### Swap partitions

Having swap active on resources dedicated to the OpenQuake Engine is
_strongly discouraged_ because of the performance penality when it's
being used. It will likely increase by many orders of magnitude the
time required to complete the job, thus making the job actually stuck.
It is much better to get a MemoryError and then reduce the size of the job.

## Installation

Please use the [Universal installation script](universal.md) in
`server` mode or `devel_server` mode. The installer will save the
Python code in the folder `/opt/openquake/venv`. Since
`/opt/openquake` is exported to the workers via NFS there will be no
need to install anything on the worker nodes except Python.

The master and the workers must run the same version of the engine,
since they exchange pickles of engine objects: the shared `/opt/openquake`
installation guarantees it. The workers also refuse the tasks of a master
running another version.

## OpenQuake Engine 'master' node configuration File

```{warning}
The `[dbserver]` section of `openquake.cfg` does not exist anymore.
Starting from version 3.27 its keys live in the `[server]` section:

- `host`, `receiver_host` and `receiver_ports` keep their names;
- `file` has been renamed `dbfile`;
- the `port` key has been removed;
- the `oq dbserver` command and the DbServer daemon have been removed.

Versions up to 3.26, including the LTS release 3.23, still use the
`[dbserver]` section with the `file` key, so the configuration files
must be updated when upgrading.
```

### Enable zmq distribution

The following file (on all nodes) should be modified to enable
*zmq* support:

`/opt/openquake/venv/openquake.cfg`

```
[distribution]
# run the calculations on the workers listed in [zworkers]
oq_distribute = zmq

[server]
# address of the master node: it must be the same on the master and on all
# the workers, since the workers refuse the tasks if it differs
host = < IP address of master>
# address the workers use to send the results back to the master; if empty,
# the IP address of the hostname of the master node is used
receiver_host =
receiver_ports = 1912-1930

[zworkers]
host_cores = < IP address of worker1> -1, < IP address of worker2> -1
ctrl_port = 1909
```

Notice that the -1 in `< IP address of worker1> -1` means that all the
cores in that worker will be used. You can use a number between 0 and
the maximum number of available core to limit the resource usage. The
engine will automatically start and stop zmq processes on the worker
nodes at each new calculation, *provided the user openquake, who runs the
WebUI, has ssh access to the workers* (see the section below).  Please note
that you must list explicitly the workers that you want to use.

### Users and the WebUI

On a server installation the calculation of a regular user runs in the
user's own process, with the data in `shared_dir/<user>/oqdata`, while the
workers run as the user `openquake`. The database and the workers are
reached through the WebUI: the engine of a regular user calls the internal
API of the WebUI, at the address `server` of the `[webapi]` section of
`openquake.cfg` (by default `http://localhost:8800`), with the key `authkey`
of the same section, which the installer sets on the master node. Therefore:

- the `openquake-webui` service must be running on the master node, also
  when the calculations are launched from the command line;
- on every other node from which the users run calculations, `[webapi] server`
  must be the address of the WebUI of the master node, and `authkey` must be
  the same key;
- the WebUI starts and stops the workers as the user `openquake`, over ssh.

### Configuring the WebUI service

The required systemd service is configured by the universal installer into the folder /etc/systemd/system/.
In a `server` or `devel_server` installation on a machine running systemd, `install.py` also creates or upgrades the database and then enables and starts the service, so the WebUI is running as soon as the installation is complete.

#### Master node

- OpenQuake Engine WebUI - `openquake-webui.service`

### Monitoring zmq

`oq workers status` can be used to check the status of the worker nodes and the task distribution. An output like this is produced:

```
$ oq workers status
[('192.168.2.1:1909', 1, 64), ('192.168.2.2:1909', 7, 64), ('192.168.2.3:1909', 7, 64)]
```
For each worker in the cluster you can see its IP and port (`host:port`) and the cores which are
currently running with respect to the number of cores available (for instance
on the host 192.168.2.1 only 1 core of 64 is running, while in the other
two workers 7 cores are running each).

There are a few useful commands to manage the workers, to be run as user
`openquake`:

- `oq workers start` is used to start the workers
- `oq workers stop` is used to stop the workers nicely
- `oq workers kill` is used to send a hard `kill -9` to the workers
- `oq workers debug` is used to test that the installation is correct

If a calculation is stuck in the "executing" state due to an IT
problem (like the cluster running out of memory followed by an `oq
workers kill`) you can fix its status with the command `oq abort XXX`
where `XXX` is the calculation ID.

## Running calculations

Jobs can be submitted through the master node using the `oq engine` command line interface, the API or the WebUI if active. See the documentation about [how to run a calculation](../running-calculations/unix.rst) or about how to use the [WebUI](server.md)
