"""Access lists for the system install's folders and files on Windows.

Each is given a protected list of its own: nothing inherited from the folder
above (`%ProgramData%` lets every user create files), and set with
SetFileSecurity, which changes the one object named and does not carry the
change into what is under it. A folder's entries are inherited by what is made
in it later.

Only ever used on names in a folder the daemon's account cannot write, so
that a name cannot be swapped for a link between the check and the change.
"""
import os
import stat
from pathlib import Path
from typing import List, Sequence, Tuple

import ntsecuritycon as con
import win32file
import win32security

SYSTEM = "S-1-5-18"
ADMINISTRATORS = "S-1-5-32-544"
FULL = con.FILE_ALL_ACCESS
READ = con.FILE_GENERIC_READ | con.FILE_GENERIC_EXECUTE
# winnt.h; ntsecuritycon has SE_DACL_PRESENT but not this.
SE_DACL_PROTECTED = 0x1000

Grants = Sequence[Tuple[str, int]]
ADMINS: Grants = ((SYSTEM, FULL), (ADMINISTRATORS, FULL))


def descriptor(grants: Grants, folder: bool):
    """A security descriptor allowing each (SID, access) and no one else."""
    acl = win32security.ACL()
    flags = con.OBJECT_INHERIT_ACE | con.CONTAINER_INHERIT_ACE if folder else 0
    for sid, access in grants:
        acl.AddAccessAllowedAceEx(win32security.ACL_REVISION_DS, flags, access,
                                  win32security.ConvertStringSidToSid(sid))
    sd = win32security.SECURITY_DESCRIPTOR()
    # Owned by the administrators: an owner may always rewrite the list.
    sd.SetSecurityDescriptorOwner(win32security.ConvertStringSidToSid(ADMINISTRATORS), 0)
    sd.SetSecurityDescriptorDacl(1, acl, 0)
    sd.SetSecurityDescriptorControl(SE_DACL_PROTECTED, SE_DACL_PROTECTED)
    return sd


def give(path: Path, grants: Grants, folder: bool) -> None:
    """Replace the owner and access list of `path`, and of nothing under it."""
    win32security.SetFileSecurity(
        str(path), win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION,
        descriptor(grants, folder))


def make_folder(path: Path, grants: Grants) -> None:
    """A new folder with this access list from the start: no moment in which
    it has the one it would inherit. Fails if the name is taken."""
    attributes = win32security.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = descriptor(grants, folder=True)
    attributes.bInheritHandle = 0
    win32file.CreateDirectory(str(path), attributes)


def grants_of(path: Path) -> List[Tuple[str, int]]:
    """(SID, access) of each entry in the access list of `path`: for checks."""
    sd = win32security.GetFileSecurity(str(path), win32security.DACL_SECURITY_INFORMATION)
    acl = sd.GetSecurityDescriptorDacl()
    out = []
    for i in range(acl.GetAceCount()):
        (_, _), access, sid = acl.GetAce(i)
        out.append((win32security.ConvertSidToStringSid(sid), access))
    return out


def is_protected(path: Path) -> bool:
    sd = win32security.GetFileSecurity(str(path), win32security.DACL_SECURITY_INFORMATION)
    control, _ = sd.GetSecurityDescriptorControl()
    return bool(control & SE_DACL_PROTECTED)


def owner_of(path: Path) -> str:
    sd = win32security.GetFileSecurity(str(path), win32security.OWNER_SECURITY_INFORMATION)
    return win32security.ConvertSidToStringSid(sd.GetSecurityDescriptorOwner())


def refuse_foreign(root: Path, owners: Sequence[str]) -> None:
    """Raise if anything at or under `root` is a link (a junction, a symbolic
    link) or is owned by an account not in `owners`: someone else's, made
    there before the access lists were set. Not followed into a link."""
    def check(path: Path, attributes: int) -> None:
        if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise RuntimeError(f"{path} is a link. Remove it, then run this again.")
        owner = owner_of(path)
        if owner not in owners:
            raise RuntimeError(f"{path} is owned by {owner}, not by the administrators. "
                               "Remove it, then run this again.")

    check(root, os.lstat(root).st_file_attributes)
    folders = [root]
    while folders:
        with os.scandir(folders.pop()) as entries:
            for entry in entries:
                check(Path(entry.path), entry.stat(follow_symlinks=False).st_file_attributes)
                if entry.is_dir(follow_symlinks=False):
                    folders.append(Path(entry.path))
