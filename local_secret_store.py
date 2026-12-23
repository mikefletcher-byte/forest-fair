"""Windows CurrentUser DPAPI profile storage. No plaintext files, output, or env writes.

Linux imports are harmless; Windows APIs are loaded only when a Store is used.
The Windows logon identity is the security boundary, not a separate password.
"""
import ctypes
from ctypes import wintypes as W
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time

HEADER = b"FFDPAPI1\x00"
MAX_FILE = 1024 * 1024
MAX_CLEAR = 65536
OK_FIELDS = frozenset({"application_key", "access_token", "application_secret_key"})


class VaultError(Exception):
    """Fixed labels only."""
    def __init__(self, kind):
        self.kind = kind
        super().__init__(kind)


class BLOB(ctypes.Structure):
    _fields_ = [("cbData", W.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


class ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [("AceCount", W.DWORD), ("AclBytesInUse", W.DWORD), ("AclBytesFree", W.DWORD)]


class ACCESS_ALLOWED_ACE(ctypes.Structure):
    _fields_ = [("AceType", W.BYTE), ("AceFlags", W.BYTE), ("AceSize", W.WORD),
                ("Mask", W.DWORD), ("SidStart", W.DWORD)]


def default_root():
    if os.name != "nt":
        raise VaultError("windows_only")
    value = os.environ.get("LOCALAPPDATA")
    if not value:
        raise VaultError("localappdata_missing")
    return Path(value) / "ForestFair" / "Secrets"


def namespace_name(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value)
            or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", value)):
        raise VaultError("invalid_namespace")
    return value


def validate_values(values):
    if not isinstance(values, dict) or not values:
        raise VaultError("invalid_values")
    for key, value in values.items():
        namespace_name(key)
        if not isinstance(value, str) or not value or len(value) > 16000 or "\x00" in value:
            raise VaultError("invalid_values")
    return dict(values)


def validate_ok(values):
    values = validate_values(values)
    if set(values) != OK_FIELDS or any(len(v)>4096 or any(c.isspace() for c in v) for v in values.values()):
        raise VaultError("invalid_ok_profile")
    return values


def _apis():
    if os.name != "nt":
        raise VaultError("windows_only")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    def sig(dll,name,args,restype):
        f=getattr(dll,name);f.argtypes=args;f.restype=restype
        return f
    P=ctypes.c_void_p
    PP=ctypes.POINTER(P)
    sig(kernel,"GetCurrentProcess",[],W.HANDLE)
    sig(kernel,"CloseHandle",[W.HANDLE],W.BOOL)
    sig(kernel,"LocalFree",[P],P)
    sig(kernel,"GetFileAttributesW",[W.LPCWSTR],W.DWORD)
    sig(adv,"OpenProcessToken",[W.HANDLE,W.DWORD,ctypes.POINTER(W.HANDLE)],W.BOOL)
    sig(adv,"GetTokenInformation",[W.HANDLE,W.DWORD,P,W.DWORD,ctypes.POINTER(W.DWORD)],W.BOOL)
    sig(adv,"ConvertSidToStringSidW",[P,PP],W.BOOL)
    sig(adv,"ConvertStringSecurityDescriptorToSecurityDescriptorW",[W.LPCWSTR,W.DWORD,PP,P],W.BOOL)
    sig(adv,"GetSecurityDescriptorDacl",[P,ctypes.POINTER(W.BOOL),PP,ctypes.POINTER(W.BOOL)],W.BOOL)
    sig(adv,"SetNamedSecurityInfoW",[W.LPWSTR,W.DWORD,W.DWORD,P,P,P,P],W.DWORD)
    sig(adv,"GetNamedSecurityInfoW",[W.LPCWSTR,W.DWORD,W.DWORD,PP,PP,PP,PP,PP],W.DWORD)
    sig(adv,"GetSecurityDescriptorControl",[P,ctypes.POINTER(W.WORD),ctypes.POINTER(W.DWORD)],W.BOOL)
    sig(adv,"GetAclInformation",[P,P,W.DWORD,W.DWORD],W.BOOL)
    sig(adv,"GetAce",[P,W.DWORD,PP],W.BOOL)
    B=ctypes.POINTER(BLOB)
    sig(crypt,"CryptProtectData",[B,W.LPCWSTR,B,P,P,W.DWORD,B],W.BOOL)
    sig(crypt,"CryptUnprotectData",[B,PP,B,P,P,W.DWORD,B],W.BOOL)
    return kernel,adv,crypt


def _sid_string(kernel,adv,sid):
    out=ctypes.c_void_p()
    if not adv.ConvertSidToStringSidW(sid,ctypes.byref(out)):
        raise VaultError("sid_unavailable")
    try:
        return ctypes.wstring_at(out)
    finally:
        kernel.LocalFree(out)


def current_sid():
    kernel,adv,_=_apis()
    token=W.HANDLE()
    if not adv.OpenProcessToken(kernel.GetCurrentProcess(),0x0008,ctypes.byref(token)):
        raise VaultError("sid_unavailable")
    try:
        size=W.DWORD()
        adv.GetTokenInformation(token,1,None,0,ctypes.byref(size))
        if not size.value:
            raise VaultError("sid_unavailable")
        buf=ctypes.create_string_buffer(size.value)
        if not adv.GetTokenInformation(token,1,buf,size,ctypes.byref(size)):
            raise VaultError("sid_unavailable")
        sid=ctypes.cast(buf,ctypes.POINTER(ctypes.c_void_p))[0]
        return _sid_string(kernel,adv,sid)
    finally:
        kernel.CloseHandle(token)


def _attributes(path):
    kernel,_,_=_apis()
    flags=kernel.GetFileAttributesW(str(path))
    if flags==0xffffffff:
        if ctypes.get_last_error() in (2,3):
            return None
        raise VaultError("path_unavailable")
    if flags & 0x400:
        raise VaultError("reparse_point_forbidden")
    return flags


def _check_path(path,directory):
    attrs=_attributes(path)
    if attrs is None:
        raise VaultError("profile_missing")
    if bool(attrs & 0x10)!=directory:
        raise VaultError("unexpected_path_type")


def _set_acl(path,sid,directory):
    _check_path(path,directory)
    kernel,adv,_=_apis()
    sd=ctypes.c_void_p()
    flags="OICI" if directory else ""
    sddl=f"D:P(A;{flags};FA;;;{sid})(A;{flags};FA;;;SY)"
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl,1,ctypes.byref(sd),None):
        raise VaultError("acl_set_failed")
    try:
        present=W.BOOL(); defaulted=W.BOOL(); dacl=ctypes.c_void_p()
        if not adv.GetSecurityDescriptorDacl(sd,ctypes.byref(present),ctypes.byref(dacl),ctypes.byref(defaulted)) or not present.value or not dacl:
            raise VaultError("acl_set_failed")
        # SE_FILE_OBJECT + DACL_SECURITY_INFORMATION + PROTECTED_DACL_SECURITY_INFORMATION
        if adv.SetNamedSecurityInfoW(str(path),1,0x80000004,None,None,dacl,None)!=0:
            raise VaultError("acl_set_failed")
    finally:
        kernel.LocalFree(sd)
    _check_acl(path,sid,directory)


def _check_acl(path,sid,directory):
    _check_path(path,directory)
    kernel,adv,_=_apis()
    dacl=ctypes.c_void_p(); sd=ctypes.c_void_p()
    if adv.GetNamedSecurityInfoW(str(path),1,4,None,None,ctypes.byref(dacl),None,ctypes.byref(sd))!=0:
        raise VaultError("acl_check_failed")
    try:
        ctl=W.WORD();rev=W.DWORD()
        if (not sd or not dacl or not adv.GetSecurityDescriptorControl(sd,ctypes.byref(ctl),ctypes.byref(rev))
                or not ctl.value & 0x1000):
            raise VaultError("acl_not_private")
        info=ACL_SIZE_INFORMATION()
        if not adv.GetAclInformation(dacl,ctypes.byref(info),ctypes.sizeof(info),2) or info.AceCount!=2:
            raise VaultError("acl_not_private")
        subjects=[]
        for i in range(info.AceCount):
            ptr=ctypes.c_void_p()
            if not adv.GetAce(dacl,i,ctypes.byref(ptr)):
                raise VaultError("acl_not_private")
            ace=ctypes.cast(ptr,ctypes.POINTER(ACCESS_ALLOWED_ACE)).contents
            if ace.AceType!=0 or ace.Mask!=0x1f01ff or ace.AceFlags!=(3 if directory else 0):
                raise VaultError("acl_not_private")
            subjects.append(_sid_string(kernel,adv,ptr.value+ACCESS_ALLOWED_ACE.SidStart.offset))
        if sorted(subjects)!=sorted([sid,"S-1-5-18"]):
            raise VaultError("acl_not_private")
    finally:
        if sd:
            kernel.LocalFree(sd)


def _blob(data):
    buf=(ctypes.c_ubyte*len(data)).from_buffer_copy(data)
    return BLOB(len(data),ctypes.cast(buf,ctypes.POINTER(ctypes.c_ubyte))),buf


def dpapi(data,entropy,*,decrypt=False):
    """Only CRYPTPROTECT_UI_FORBIDDEN (0x1); no machine-wide protection."""
    kernel,_,crypt=_apis()
    inp,ibuf=_blob(data); salt,sbuf=_blob(entropy); out=BLOB()
    desc=ctypes.c_void_p()
    try:
        if decrypt:
            ok=crypt.CryptUnprotectData(ctypes.byref(inp),ctypes.byref(desc),ctypes.byref(salt),None,None,1,ctypes.byref(out))
        else:
            ok=crypt.CryptProtectData(ctypes.byref(inp),None,ctypes.byref(salt),None,None,1,ctypes.byref(out))
        if not ok or not out.pbData or not out.cbData:
            raise VaultError("decryption_failed" if decrypt else "encryption_failed")
        return ctypes.string_at(out.pbData,out.cbData)
    finally:
        ctypes.memset(ibuf,0,len(ibuf));ctypes.memset(sbuf,0,len(sbuf))
        if out.pbData:
            ctypes.memset(out.pbData,0,out.cbData)
            kernel.LocalFree(ctypes.cast(out.pbData,ctypes.c_void_p))
        if desc:
            kernel.LocalFree(desc)


class SecretStore:
    """Reusable isolated project/application/profile. Protected directory and files."""
    def __init__(self,project,application,profile,*,root=None):
        self.root=Path(root) if root is not None else default_root()
        self.project=namespace_name(project)
        self.application=namespace_name(application)
        self.profile=namespace_name(profile)
        self.directory=self.root/self.project/self.application
        self.file=self.directory/(self.profile+".dpapi")
        self.lockfile=self.directory/(self.profile+".lock")
        self.entropy=hashlib.sha256(("ForestFair/DPAPI/v1/"+"/".join((project,application,profile)).casefold()).encode()).digest()

    def _directories(self,create=False):
        sid=current_sid()
        # The application's root parent is not modified except creation if missing.
        if create:
            self.root.parent.mkdir(parents=True,exist_ok=True)
        _check_path(self.root.parent,True)
        for directory in (self.root,self.root/self.project,self.directory):
            if create and _attributes(directory) is None:
                try:
                    directory.mkdir()
                except FileExistsError:
                    pass
                _set_acl(directory,sid,True)
            else:
                _check_acl(directory,sid,True)
        return sid

    def load(self):
        if _attributes(self.file) is None:
            raise VaultError("profile_missing")
        sid=self._directories()
        _check_acl(self.file,sid,False)
        if self.file.stat().st_size>MAX_FILE:
            raise VaultError("corrupt_profile")
        encrypted=self.file.read_bytes()
        if not encrypted.startswith(HEADER) or len(encrypted)<=len(HEADER):
            raise VaultError("corrupt_profile")
        clear=bytearray(dpapi(encrypted[len(HEADER):],self.entropy,decrypt=True))
        try:
            if len(clear)>MAX_CLEAR:
                raise VaultError("corrupt_profile")
            try:
                payload=json.loads(clear)
                if payload.get("schema")!=1:
                    raise VaultError("corrupt_profile")
                return validate_values(payload["values"])
            except (ValueError,TypeError,KeyError,AttributeError,UnicodeError):
                raise VaultError("corrupt_profile") from None
        finally:
            clear[:]=b"\0"*len(clear)

    @contextmanager
    def _locked(self,create):
        import msvcrt
        sid=self._directories(create)
        attrs=_attributes(self.lockfile)
        try:
            with self.lockfile.open("xb") as f:
                _set_acl(self.lockfile,sid,False)
                f.write(b"\0")
        except FileExistsError:
            _check_acl(self.lockfile,sid,False)
        with self.lockfile.open("r+b") as f:
            deadline=time.monotonic()+5
            while True:
                try:
                    f.seek(0);msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
                    break
                except OSError:
                    if time.monotonic()>=deadline:
                        raise VaultError("profile_busy") from None
                    time.sleep(.05)
            try:
                yield sid
            finally:
                f.seek(0);msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)

    def update(self,changes,*,validator=validate_values):
        changes=validate_values(changes)
        with self._locked(True) as sid:
            try:
                old=self.load()
            except VaultError as e:
                if e.kind!="profile_missing":
                    raise
                old={}
            values=validator({**old,**changes})
            clear=bytearray(json.dumps({"schema":1,"values":values},ensure_ascii=False,separators=(",",":")).encode("utf-8"))
            try:
                if len(clear)>MAX_CLEAR:
                    raise VaultError("invalid_values")
                encrypted=HEADER+dpapi(clear,self.entropy)
            finally:
                clear[:]=b"\0"*len(clear)
            fd,name=tempfile.mkstemp(prefix=".vault-",suffix=".tmp",dir=self.directory)
            temp=Path(name)
            try:
                with os.fdopen(fd,"wb") as file:
                    _set_acl(temp,sid,False)
                    file.write(encrypted)
                    file.flush();os.fsync(file.fileno())
                os.replace(temp,self.file)
                _check_acl(self.file,sid,False)
            finally:
                if temp.exists():
                    temp.unlink()

    def delete(self,*,confirmed=False):
        if confirmed is not True:
            raise VaultError("confirmation_required")
        with self._locked(False) as sid:
            _check_acl(self.file,sid,False)
            self.file.unlink()

    def status(self,*,validator=validate_values):
        try:
            validator(self.load())
            return "stored"
        except VaultError as exc:
            return exc.kind


def ok_store(*,root=None):
    return SecretStore("ForestFair","OK","OK_Publisher",root=root)


def load_ok_profile():
    return validate_ok(ok_store().load())


def needed_update(api_code):
    """Only documented field-specific errors; do not assume ambiguous failures."""
    if api_code in (102,103,453):
        return ("access_token",)
    if api_code==101:
        return ("application_key",)
    if api_code==104:
        return ("application_secret_key","access_token")
    return ()
