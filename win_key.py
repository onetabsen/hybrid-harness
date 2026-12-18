"""Wrap an optional test key with current-user DPAPI. No machine-wide binding."""
from __future__ import annotations
import os,ctypes
from ctypes import wintypes as W
from pathlib import Path
import re
def dpapi(data:bytes,protect:bool)->bytes:
    if os.name!='nt' or not 1<=len(data)<=8192:
        raise ValueError('Windows DPAPI is required')
    class Blob(ctypes.Structure):
        _fields_=[('size',W.DWORD),('ptr',ctypes.POINTER(ctypes.c_ubyte))]
    buf=(ctypes.c_ubyte*len(data)).from_buffer_copy(data)
    given=Blob(len(data),buf)
    out=Blob()
    crypt=ctypes.WinDLL('crypt32',use_last_error=True)
    free=ctypes.WinDLL('kernel32',use_last_error=True).LocalFree
    free.argtypes=[ctypes.c_void_p]
    free.restype=ctypes.c_void_p
    fn=crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    fn.argtypes=[ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,
                 ctypes.c_void_p,W.DWORD,ctypes.POINTER(Blob)]
    fn.restype=W.BOOL
    try:
        # CRYPTPROTECT_UI_FORBIDDEN only. Do not set CRYPTPROTECT_LOCAL_MACHINE.
        if not fn(ctypes.byref(given),None,None,None,None,1,ctypes.byref(out)):
            raise ValueError("DPAPI operation failed")
        return ctypes.string_at(out.ptr,out.size)
    finally:
        ctypes.memset(buf,0,len(data))
        if out.ptr:
            ctypes.memset(out.ptr,0,out.size)
            free(out.ptr)
def load_private(path:Path)->str:
    if path.is_symlink() or path.parent.is_symlink() or path.resolve()!=path or path.stat().st_size>8192:
        raise ValueError("Invalid key path")
    s=dpapi(path.read_bytes(),False).decode("ascii")
    if not re.fullmatch(r"[a-zA-Z0-9._-]{12,256}",s):
        raise ValueError("Incorrect key format")
    return s
