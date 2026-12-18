"""Owner-only Windows ACLs for IPC state. Loaded only on Windows."""

import ctypes as C
import sys
from ctypes import wintypes as W
from pathlib import Path

assert sys.platform == "win32"

_kernel = C.WinDLL("kernel32", use_last_error=True)
_advapi = C.WinDLL("advapi32", use_last_error=True)
_P = C.c_void_p
_PP = C.POINTER(_P)
_OWNER_DACL = 0x5  # OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION


class _Attributes(C.Structure):
    _fields_ = [("length", W.DWORD), ("descriptor", _P), ("inherit", W.BOOL)]


def _function(dll, name, args, result):
    function = getattr(dll, name)
    function.argtypes = args
    function.restype = result
    return function


_process = _function(_kernel, "GetCurrentProcess", (), W.HANDLE)
_close = _function(_kernel, "CloseHandle", (W.HANDLE,), W.BOOL)
_free = _function(_kernel, "LocalFree", (_P,), _P)
_open_token = _function(_advapi, "OpenProcessToken", (W.HANDLE, W.DWORD, C.POINTER(W.HANDLE)), W.BOOL)
_token_info = _function(_advapi, "GetTokenInformation", (W.HANDLE, C.c_int, _P, W.DWORD,
                                                         C.POINTER(W.DWORD)), W.BOOL)
_sid_string = _function(_advapi, "ConvertSidToStringSidW", (_P, _PP), W.BOOL)
_from_string = _function(_advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
                          (W.LPCWSTR, W.DWORD, _PP, C.POINTER(W.DWORD)), W.BOOL)
_to_string = _function(_advapi, "ConvertSecurityDescriptorToStringSecurityDescriptorW",
                        (_P, W.DWORD, W.DWORD, _PP, C.POINTER(W.DWORD)), W.BOOL)
_create = _function(_kernel, "CreateDirectoryW", (W.LPCWSTR, C.POINTER(_Attributes)), W.BOOL)
_get_security = _function(_advapi, "GetNamedSecurityInfoW",
                          (W.LPCWSTR, C.c_int, W.DWORD, _PP, _PP, _PP, _PP, _PP), W.DWORD)


def _current_sid() -> str:
    token = W.HANDLE()
    if not _open_token(_process(), 0x0008, C.byref(token)):  # TOKEN_QUERY
        raise C.WinError(C.get_last_error())
    try:
        length = W.DWORD()
        _token_info(token, 1, None, 0, C.byref(length))  # TokenUser
        data = C.create_string_buffer(length.value)
        if not _token_info(token, 1, data, length.value, C.byref(length)):
            raise C.WinError(C.get_last_error())
        sid = C.cast(data, _PP)[0]  # TOKEN_USER begins with the SID pointer.
        value = _P()
        if not _sid_string(sid, C.byref(value)):
            raise C.WinError(C.get_last_error())
        try:
            return C.wstring_at(value)
        finally:
            _free(value)
    finally:
        _close(token)


def _descriptor_string(descriptor: _P) -> str:
    value = _P()
    if not _to_string(descriptor, 1, _OWNER_DACL, C.byref(value), None):
        raise C.WinError(C.get_last_error())
    try:
        return C.wstring_at(value)
    finally:
        _free(value)


_SID = _current_sid()
_descriptor = _P()
if not _from_string(f"O:{_SID}D:P(A;OICI;FA;;;{_SID})", 1, C.byref(_descriptor), None):
    raise C.WinError(C.get_last_error())
try:
    _DIRECTORY_ACL = _descriptor_string(_descriptor)
finally:
    _free(_descriptor)


def create_directory(path: Path) -> None:
    descriptor = _P()
    if not _from_string(_DIRECTORY_ACL, 1, C.byref(descriptor), None):
        raise C.WinError(C.get_last_error())
    try:
        attrs = _Attributes(C.sizeof(_Attributes), descriptor, False)
        if not _create(str(path), C.byref(attrs)):
            error = C.get_last_error()
            if error != 183:  # ERROR_ALREADY_EXISTS
                raise C.WinError(error)
    finally:
        _free(descriptor)


def has_private_acl(path: Path, *, directory: bool) -> bool:
    descriptor = _P()
    error = _get_security(str(path), 1, _OWNER_DACL, None, None, None, None, C.byref(descriptor))
    if error:
        raise C.WinError(error)
    try:
        actual = _descriptor_string(descriptor)
    finally:
        _free(descriptor)
    if directory:
        return actual.replace("D:PAI(", "D:P(") == _DIRECTORY_ACL
    owner, ace = _DIRECTORY_ACL.split("D:P", 1)
    actual_owner, _, actual_acl = actual.partition("D:")
    # Elevated processes may create files owned by built-in Administrators.
    # Files inherit the directory's single access ACE without child-inheritance flags.
    return actual_owner in {owner, "O:BA"} and actual_acl.removeprefix("AI") == ace.replace(";OICI;", ";ID;")
