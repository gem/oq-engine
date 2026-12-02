import pytest
from openquake.baselib import hdf5
from openquake.commonlib import datastore, __version__
from openquake.engine.export import core


def test_failed_export_closes_datastore(tmp_path, monkeypatch):
    path = str(tmp_path / 'calc_1.hdf5')
    with hdf5.File(path, 'w') as h5:
        h5.attrs['engine_version'] = __version__
    opened = []
    read = datastore.read

    def track_read(*args, **kwargs):
        dstore = read(*args, **kwargs)
        opened.append(dstore)
        return dstore

    monkeypatch.setattr(core.datastore, 'read', track_read)
    with pytest.raises(core.DataStoreExportError):
        core.export_from_db(('XXX', 'csv'), path, str(tmp_path),
                            str(tmp_path))
    assert len(opened) == 1
    assert opened[0].hdf5 == ()
