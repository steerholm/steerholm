"""Logging a person on without their password, on Windows (S4U).

The spawner, running as SYSTEM, starts each server as its owner with no one
signed in. Windows' way to get a token for an account without its password is
a "service for user" logon: MSV1_0 for local accounts (including ones linked
to a Microsoft account), Kerberos for Active Directory accounts on a machine
joined to the domain. It is how Task Scheduler runs "whether the user is
logged on or not" without a stored password, and how Cygwin's `seteuid` works
(winsup/cygwin/sec/auth.cc, `s4uauth`), which this follows.

What the token cannot do, by design: authenticate to the network as the user,
or open what Windows encrypts with the user's password (DPAPI, Credential
Manager). Entra ID accounts have no S4U logon at all.

pywin32 has no LsaLogonUser, so that call is made through ctypes.
"""
import ctypes
from ctypes import wintypes

import pywintypes
import win32api
import win32con
import win32security

_secur32 = ctypes.WinDLL("secur32")
_advapi32 = ctypes.WinDLL("advapi32")

_NETWORK_LOGON = 3              # SECURITY_LOGON_TYPE: no batch-logon right needed
_S4U_LOGON = 12                 # MsV1_0S4ULogon and KerbS4ULogon are both 12
_MSV1_0 = b"MICROSOFT_AUTHENTICATION_PACKAGE_V1_0"
_KERBEROS = b"Kerberos"
_NAME_CANONICAL, _NAME_SAM_COMPATIBLE, _NAME_USER_PRINCIPAL = 7, 2, 8


class _LsaString(ctypes.Structure):
    _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT),
                ("Buffer", ctypes.c_char_p)]


class _UnicodeString(ctypes.Structure):
    _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT),
                ("Buffer", ctypes.c_void_p)]


class _S4uLogon(ctypes.Structure):
    # MSV1_0_S4U_LOGON (UserPrincipalName, DomainName) and KERB_S4U_LOGON
    # (ClientUpn, ClientRealm) share this layout.
    _fields_ = [("MessageType", wintypes.ULONG), ("Flags", wintypes.ULONG),
                ("First", _UnicodeString), ("Second", _UnicodeString)]


class _Luid(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _TokenSource(ctypes.Structure):
    _fields_ = [("SourceName", ctypes.c_char * 8), ("SourceIdentifier", _Luid)]


class _QuotaLimits(ctypes.Structure):
    _fields_ = [("PagedPoolLimit", ctypes.c_size_t), ("NonPagedPoolLimit", ctypes.c_size_t),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("PagefileLimit", ctypes.c_size_t), ("TimeLimit", ctypes.c_longlong)]


_secur32.LsaRegisterLogonProcess.argtypes = (
    ctypes.POINTER(_LsaString), ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.ULONG))
_secur32.LsaRegisterLogonProcess.restype = wintypes.LONG
_secur32.LsaLookupAuthenticationPackage.argtypes = (
    wintypes.HANDLE, ctypes.POINTER(_LsaString), ctypes.POINTER(wintypes.ULONG))
_secur32.LsaLookupAuthenticationPackage.restype = wintypes.LONG
_secur32.LsaLogonUser.argtypes = (
    wintypes.HANDLE, ctypes.POINTER(_LsaString), ctypes.c_int, wintypes.ULONG, ctypes.c_void_p,
    wintypes.ULONG, ctypes.c_void_p, ctypes.POINTER(_TokenSource), ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(wintypes.ULONG), ctypes.POINTER(_Luid), ctypes.POINTER(wintypes.HANDLE),
    ctypes.POINTER(_QuotaLimits), ctypes.POINTER(wintypes.LONG))
_secur32.LsaLogonUser.restype = wintypes.LONG
_secur32.LsaFreeReturnBuffer.argtypes = (ctypes.c_void_p,)
_secur32.LsaDeregisterLogonProcess.argtypes = (wintypes.HANDLE,)
_advapi32.LsaNtStatusToWinError.argtypes = (wintypes.LONG,)
_advapi32.LsaNtStatusToWinError.restype = wintypes.ULONG


def s4u_token(name: str, domain: str):
    """A primary token for the account `domain\\name`, without its password.
    Needs SeTcbPrivilege (SYSTEM has it)."""
    enable_privileges(win32con.SE_TCB_NAME)
    local = domain.upper() == win32api.GetComputerName().upper()
    if local:
        package, first, second = _MSV1_0, name, domain
    else:
        package, first, second = _KERBEROS, _principal_name(name, domain), None

    lsa = wintypes.HANDLE()
    mode = wintypes.ULONG()
    process_name = _lsa_string(b"Steerholm")
    _check(_secur32.LsaRegisterLogonProcess(ctypes.byref(process_name), ctypes.byref(lsa),
                                            ctypes.byref(mode)), "LsaRegisterLogonProcess")
    try:
        package_id = wintypes.ULONG()
        package_name = _lsa_string(package)
        _check(_secur32.LsaLookupAuthenticationPackage(lsa, ctypes.byref(package_name),
                                                       ctypes.byref(package_id)),
               "LsaLookupAuthenticationPackage")
        buffer, size = _s4u_logon(first, second)
        source = _TokenSource(b"Steerhlm", _Luid(0, 0))
        profile, profile_size = ctypes.c_void_p(), wintypes.ULONG()
        luid, token, quotas, sub_status = _Luid(), wintypes.HANDLE(), _QuotaLimits(), wintypes.LONG()
        _check(_secur32.LsaLogonUser(
            lsa, ctypes.byref(process_name), _NETWORK_LOGON, package_id, buffer, size, None,
            ctypes.byref(source), ctypes.byref(profile), ctypes.byref(profile_size),
            ctypes.byref(luid), ctypes.byref(token), ctypes.byref(quotas),
            ctypes.byref(sub_status)), f"S4U logon of {domain}\\{name}")
        if profile:
            _secur32.LsaFreeReturnBuffer(profile)
    finally:
        _secur32.LsaDeregisterLogonProcess(lsa)
    # A network logon gives an impersonation token; starting a process takes
    # a primary one.
    network = pywintypes.HANDLE(token.value)
    try:
        return win32security.DuplicateTokenEx(
            network, win32security.SecurityImpersonation, win32con.MAXIMUM_ALLOWED,
            win32security.TokenPrimary)
    finally:
        network.Close()


def enable_privileges(*names: str) -> None:
    """Enable privileges this process holds; ones it does not hold are skipped."""
    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32con.TOKEN_ADJUST_PRIVILEGES | win32con.TOKEN_QUERY)
    try:
        for name in names:
            try:
                luid = win32security.LookupPrivilegeValue(None, name)
                win32security.AdjustTokenPrivileges(token, False,
                                                     [(luid, win32con.SE_PRIVILEGE_ENABLED)])
            except pywintypes.error:
                pass
    finally:
        token.Close()


def _principal_name(name: str, domain: str) -> str:
    """`name@dns.domain`, which Kerberos needs, for `DOMAIN\\name`."""
    sam = f"{domain}\\{name}"
    try:
        return win32security.TranslateName(sam, _NAME_SAM_COMPATIBLE, _NAME_USER_PRINCIPAL)
    except pywintypes.error:
        # No UPN set on the account: its DNS domain from the canonical name.
        canonical = win32security.TranslateName(sam, _NAME_SAM_COMPATIBLE, _NAME_CANONICAL)
        return f"{name}@{canonical.split('/', 1)[0]}"


def _s4u_logon(first: str, second):
    """The S4U logon structure with its strings right after it, as LsaLogonUser
    requires."""
    a = first.encode("utf-16-le")
    b = (second or "").encode("utf-16-le")
    head = ctypes.sizeof(_S4uLogon)
    buffer = ctypes.create_string_buffer(head + len(a) + len(b))
    strings = ctypes.addressof(buffer) + head
    ctypes.memmove(strings, a, len(a))
    ctypes.memmove(strings + len(a), b, len(b))
    logon = _S4uLogon.from_buffer(buffer)
    logon.MessageType, logon.Flags = _S4U_LOGON, 0
    logon.First = _UnicodeString(len(a), len(a), strings)
    logon.Second = _UnicodeString(len(b), len(b), strings + len(a) if b else None)
    return buffer, len(buffer)


def _lsa_string(text: bytes) -> _LsaString:
    return _LsaString(len(text), len(text), text)


def _check(status: int, what: str) -> None:
    if status != 0:
        code = _advapi32.LsaNtStatusToWinError(status)
        raise OSError(code, f"{what} failed: {ctypes.FormatError(code).strip()}")
