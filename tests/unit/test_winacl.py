"""The system folder's checks on Windows: what setup finds there already."""
import os
import subprocess

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows access lists")


@pytest.fixture
def winacl():
    from steerholm import winacl
    return winacl


def test_what_the_administrators_own_is_accepted(tmp_path, winacl):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "config.json").write_text("{}")
    owner = winacl.owner_of(tmp_path / "state" / "config.json")
    winacl.refuse_foreign(tmp_path, (owner, winacl.owner_of(tmp_path)))


def test_something_owned_by_another_is_refused(tmp_path, winacl):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "config.json").write_text("{}")
    with pytest.raises(RuntimeError, match="is owned by"):
        winacl.refuse_foreign(tmp_path, (winacl.SYSTEM,))


def test_a_junction_is_refused_and_not_followed(tmp_path, winacl):
    target = tmp_path / "elsewhere"
    target.mkdir()
    root = tmp_path / "Steerholm"
    root.mkdir()
    subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "state"), str(target)],
                   check=True, capture_output=True)
    owners = (winacl.owner_of(root),)
    with pytest.raises(RuntimeError, match="is a link"):
        winacl.refuse_foreign(root, owners)


def test_a_folder_made_is_the_administrators_with_its_list_from_the_start(tmp_path, winacl):
    folder = tmp_path / "made"
    winacl.make_folder(folder, winacl.ADMINS)
    assert winacl.owner_of(folder) == winacl.ADMINISTRATORS
    assert winacl.is_protected(folder)
    assert sorted(sid for sid, _ in winacl.grants_of(folder)) == sorted(
        [winacl.SYSTEM, winacl.ADMINISTRATORS])
