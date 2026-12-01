# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2018-2026 GEM Foundation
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

from contextlib import closing
import os
import sys
import pprint
import logging
import getpass
from openquake.commonlib import logs, datastore
from openquake.calculators.extract import WebExtractor
from openquake.calculators.base import expose_outputs


def main(calc_id):
    """
    Import a remote calculation into the local database. Server, username
    and password must be specified in the openquake.cfg file.
    NB: calc_id can be a local pathname to a datastore not already
    present in the database: in that case it is imported in the db.
    """
    datadir = datastore.get_datadir()
    try:
        calc_id = int(calc_id)
    except ValueError:  # assume calc_id is a pathname
        calc_id = os.path.abspath(calc_id)
        remote = False
        fname = os.path.join(datadir, os.path.basename(calc_id))
        if fname != calc_id:
            print(f'Moving into {fname}')
            os.rename(calc_id, fname)
        calc_id =  datastore.extract_calc_id_datadir(calc_id)[0]
    else:
        remote = True
    job = logs.dbcmd('get_job', calc_id)
    if job:
        sys.exit('There is already a job #%d in the local db' % calc_id)

    new_id = logs.dbcmd(
            'create_job', datadir,
            'custom',
            f'Imported {calc_id}',
            getpass.getuser(),
            None,
            'localhost')
    ds_calc = os.path.join(datadir, f'calc_{calc_id}.hdf5')
    ds_new = os.path.join(datadir, f'calc_{new_id}.hdf5')
    if remote:
        webex = WebExtractor(calc_id)
        hc_id = webex.oqparam.hazard_calculation_id
        if hc_id:
            sys.exit('The job has a parent (#%d) and cannot be '
                     'downloaded' % hc_id)
        webex.dump(ds_calc)
        webex.close()
    os.rename(ds_calc, ds_new)
    with closing(datastore.read(new_id)) as dstore:
        pprint.pprint(dstore.get_attrs('/'))
        expose_outputs(dstore, status='complete')
    logging.info(f'Imported calculation {calc_id}->{new_id} successfully')


main.calc_id = 'calculation ID or pathname ~/oqdata/calc_XXX.hdf5'
