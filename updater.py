"""Stdlib-only DKB updater: fetch what differs, replace it, roll forward.

No leftover file may ever block an update. Whether an update is running is
decided by named mutexes, which Windows releases when a process dies, never by
the existence of a lock, stage, backup or journal file. Every program file is
accepted only when its SHA256 equals the authenticated release manifest.
"""
from pathlib import Path
import argparse
import errno
import hashlib
import json
import os
import shutil
import stat
import zipfile
import ctypes
from ctypes import wintypes
import tempfile
import urllib.request
import urllib.parse
import urllib.error
import http.client
import re
import io
import sys
import uuid
import ssl
import time
import random
import logging
import math
import threading
import types
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from contextlib import contextmanager

BUNDLE_CONTRACT='biol-dkb-distribution-v1'
BUNDLE_MANIFEST='distribution-manifest.json'
# Published updaters look for these exact bytes before installing this file.
BACKUP_OPTIONAL_PROTOCOL=1
LIVE_PREPARATION_PROTOCOL=1
# prepare_update(install, offer) installs exactly the release that was approved.
OFFER_PREPARATION_PROTOCOL=1
JOURNAL='pending.json'
LOCK_WAIT=20
_progress_callback = None


def set_progress_callback(callback):
    global _progress_callback
    _progress_callback = callback


def report_progress(message):
    if _progress_callback is not None:
        _progress_callback(message)


def log_update(root,message):
    """Same file the handoff window writes; it is included in log uploads."""
    try:
        path=Path(root)/'.update/logs/DKB-update.log'
        if linked(path.parent.parent) or linked(path.parent) or linked(path):return
        path.parent.mkdir(parents=True,exist_ok=True)
        if path.exists() and path.stat().st_size>262144:os.replace(path,path.with_name('DKB-update.previous.log'))
        with path.open('a',encoding='utf-8') as stream:
            stream.write(time.strftime('%Y-%m-%d %H:%M:%S ')+message+'\n')
    except OSError:pass


def linked(path):
    """Junctions/symlinks only. OneDrive and dedup placeholders are plain files."""
    try:value=os.lstat(path)
    except OSError:return False
    return stat.S_ISLNK(value.st_mode) or bool(getattr(value,'st_reparse_tag',0)&0x20000000)


def user_file(name):
    p = Path(name)
    # Runtime package data (e.g. cv2/data) is a managed dependency, not a
    # user's DKB data directory. Component paths are still checked by safe().
    if p.parts and p.parts[0] in {'BIOL_Runtime','BIOL_Project_Base','DKB_Auto_Updater'}:
        return False
    return p.name.casefold() in {'license.dat', 'user_values.json', 'manager_identity.json'} or any(
        part.casefold() in {'settings', 'logs', 'data', 'backups', 'audit', '__pycache__'} for part in p.parts)


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1048576), b''): h.update(block)
    return h.hexdigest()


def matches(path,sha):
    try:return digest(path)==sha
    except OSError:return False


def safe(root, name):
    parts=name.split('/') if isinstance(name,str) else ()
    if (not parts or any(c in name for c in '\\:\0') or parts[0].casefold()=='.update'
            or any(p in ('','.','..') or p.endswith((' ','.')) for p in parts)):
        raise ValueError('Unsafe package path: '+str(name))
    return Path(root,*parts)


def target_path(root,name):
    """A destination for writing; never follow a link out of the installation."""
    path=safe(root,name)
    for parent in path.parents:
        if parent==Path(root):return path
        if linked(parent):raise ValueError('Linked installation folder unsupported: '+name)
    raise ValueError('Unsafe package path: '+name)


def bundle_manifest(data):
    """Parse and validate a DKB manifest (bytes) before any of its names is used."""
    value=data if isinstance(data,dict) else json.loads(data)
    if (not isinstance(value,dict) or value.get('contract')!=BUNDLE_CONTRACT or value.get('project')!='DKB'
            or value.get('app_dir')!='DKB_Auto' or not isinstance(value.get('files'),dict)):
        raise ValueError('Invalid bundle identity')
    if len({n.casefold() for n in value['files']})!=len(value['files']):raise ValueError('Duplicate manifest paths')
    for name,sha in value['files'].items():
        safe('.',name)
        if user_file(name):raise ValueError('User files cannot be updated or deleted')
        if not re.fullmatch('[0-9a-f]{64}',str(sha)):raise ValueError('Invalid manifest SHA256: '+name)
    return value


def managed_root(install):
    root=Path(install).resolve()
    candidates=[c for c in (root,root.parent) if root in (c,c/'DKB_Auto')]
    for candidate in candidates:
        for home in (candidate,candidate/'.update/backup'):
            try:value=json.loads((home/BUNDLE_MANIFEST).read_text(encoding='utf-8'))
            except (OSError,ValueError):continue
            if isinstance(value,dict) and value.get('contract')==BUNDLE_CONTRACT and value.get('project')=='DKB' and value.get('app_dir')=='DKB_Auto':
                return candidate
    for candidate in candidates:
        if bundled(candidate):return candidate
    return root


def bundled(root):
    """A lost or damaged manifest is repairable: the folder layout identifies a
    customer installation too. A development checkout never matches."""
    # An interrupted older updater can hold the whole program in its backup.
    return ((root/BUNDLE_MANIFEST).is_file()
            or ((root/'DKB_Auto').is_dir() or (root/'.update/backup/DKB_Auto').is_dir())
            and ((root/'.update').is_dir() or (root/'DKB_Auto.exe').is_file())
            and not (root/'DKB_Auto/.git').exists())


def manifest_name(root):return BUNDLE_MANIFEST if bundled(Path(root)) else 'package-manifest.json'


def installed_manifest(install):
    """What the last update recorded. Never proof that the files are intact."""
    root=managed_root(install)
    try:
        value=json.loads((root/manifest_name(root)).read_bytes())
        if not bundled(root):return value
        if isinstance(value,dict) and (value.get('project','DKB')!='DKB' or value.get('app_dir','DKB_Auto')!='DKB_Auto'):
            raise RuntimeError('Foreign installation identity')
        if not isinstance(value,dict) or not value.get('app_version'):raise ValueError('Damaged manifest')
        return bundle_manifest(value)
    except (OSError,ValueError,TypeError):
        if not bundled(root):raise
        return dict(contract=BUNDLE_CONTRACT,project='DKB',app_dir='DKB_Auto',files={})


def installed_version(root):
    root=managed_root(root)
    app=root/'DKB_Auto' if bundled(root) else root
    try:
        version=json.loads((app/'runtime/products/DKB.json').read_bytes())['app_version']
        version_key(version)
        return version
    except (OSError,ValueError,KeyError,TypeError):return installed_manifest(root).get('app_version') or '0.0.0'


@contextmanager
def mutex(name,wait=0):
    """Own a named object; ownership disappears with the process, unlike a file."""
    if os.name!='nt':
        yield True;return
    k=ctypes.WinDLL('kernel32',use_last_error=True)
    k.CreateMutexW.argtypes=[ctypes.c_void_p,wintypes.BOOL,wintypes.LPCWSTR];k.CreateMutexW.restype=wintypes.HANDLE
    k.CloseHandle.argtypes=[wintypes.HANDLE]
    end=time.monotonic()+wait
    while True:
        ctypes.set_last_error(0)
        handle=k.CreateMutexW(None,False,name)
        if not handle:raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error()!=183:break
        k.CloseHandle(handle)
        if time.monotonic()>=end:
            yield False;return
        time.sleep(.2)
    try:yield True
    finally:k.CloseHandle(handle)


@contextmanager
def app_closed(install, identity_root=None, wait=0):
    """Own the same named object as the existing runtime while swapping files."""
    root=Path(identity_root) if identity_root is not None else managed_root(install)
    app=root/'DKB_Auto' if bundled(root) else root
    app_id='DKB'
    try:
        product=json.loads((app/'runtime/products/DKB.json').read_text(encoding='utf-8'))
        if not isinstance(product,dict) or not product.get('product_code'):product={}
        if product.get('product_code','DKB')!='DKB':raise ValueError('This updater only manages its configured DKB project')
        app_id=product.get('app_id') or app_id
    except (OSError,json.JSONDecodeError):pass  # Damaged install: the published identity is fixed.
    with mutex('Local\\BIOL_Project_Runtime_SingleInstance_'+app_id,wait) as owned:
        if not owned:raise RuntimeError('Project is running; close it before updating')
        yield


# ---------------------------------------------------------------- installation

def workspace(root):
    home=Path(root)/'.update'
    if linked(home):raise ValueError('Linked update workspace unsupported')
    home.mkdir(exist_ok=True)
    return home


def write_json(path,value):
    temp=path.with_suffix('.tmp')
    with temp.open('w',encoding='utf-8') as stream:
        json.dump(value,stream,ensure_ascii=False);stream.flush();os.fsync(stream.fileno())
    os.replace(temp,path)


def remove(path):
    """Best effort: a leftover that cannot be deleted now is retried next time."""
    def writable(function,name,_):
        try:os.chmod(name,stat.S_IWRITE);function(name)
        except OSError:pass
    try:
        if path.is_dir() and not linked(path):shutil.rmtree(path,onerror=writable)
        elif os.path.lexists(path) and not linked(path):
            try:path.unlink()
            except PermissionError:os.chmod(path,stat.S_IWRITE);path.unlink()
    except OSError:pass


def unlocked(operation,budget=None):
    """Antivirus, sync and indexing hold files briefly; wait instead of failing.

    One budget is shared by a whole installation so many locked files cannot
    multiply the wait.
    """
    budget=[LOCK_WAIT] if budget is None else budget;delay=.1
    while True:
        try:return operation()
        except PermissionError:
            if budget[0]<=0:raise
            if delay==.1:report_progress('파일 사용 중 · 해제 대기')
            time.sleep(delay);budget[0]-=delay;delay=min(1,delay*2)


def replace_file(source,target,saved):
    """Replace atomically; a loaded EXE/DLL cannot be, so rename it aside."""
    if os.path.lexists(target):
        aside=saved
        try:os.link(target,saved)
        except OSError:pass  # No hard links here: keep the old file by renaming it.
        else:
            try:os.replace(source,target);return
            except PermissionError:aside=saved.with_suffix('.busy')
        if os.path.lexists(aside):aside=aside.with_suffix('.'+uuid.uuid4().hex[:8])
        try:os.replace(target,aside)
        except OSError:
            if aside!=saved:remove(saved)
            raise
        try:os.replace(source,target);return
        except BaseException:
            os.replace(aside,target)
            if aside!=saved:remove(saved)
            raise
    os.replace(source,target)


def apply(install, archive, expected_sha256):
    root=managed_root(install)
    with update_request(root,'apply',1800,wait=30):
        return _apply(root,Path(archive).resolve(),expected_sha256)


def _apply(root,archive,expected_sha256):
    home=workspace(root)
    report_progress('다운로드 파일 검증 중...')
    if digest(archive)!=expected_sha256:raise ValueError('ZIP SHA256 mismatch; installation unchanged')
    with zipfile.ZipFile(archive) as source:
        data=source.read(BUNDLE_MANIFEST);new=bundle_manifest(data);files=new['files']
        current=installed_version(root);target=new['app_version']
        if source.comment:
            guard=json.loads(source.comment)
            if (guard['target']!=target or guard['manifest']!=hashlib.sha256(data).hexdigest()
                    or guard['channel']!=update_source(root)['channel']):
                raise ValueError('Update channel or target changed')
            if target==current and not guard['repair'] and matches(root/BUNDLE_MANIFEST,guard['manifest']):
                return 'Already current: '+target
            if guard['base']!=current:raise ValueError('Installed version changed; check again')
        if re.match(r'^v?\d',str(current)) and version_key(target)<version_key(current):
            raise ValueError('Refusing version downgrade')
    salvage(root)
    old=installed_manifest(root)
    if old.get('contract')!=BUNDLE_CONTRACT:raise ValueError('Bundled installation required')
    # Keep the previous recovery files until a complete replacement plan exists.
    work=home/('work-'+uuid.uuid4().hex[:8]);work.mkdir()
    committed=keep=False
    try:
        with zipfile.ZipFile(archive) as z:
            names=z.namelist()
            if len({n.casefold() for n in names})!=len(names):raise ValueError('Duplicate ZIP paths')
            # A Full archive carries an empty license placeholder: never write it.
            listed=[n for n in names if n!=BUNDLE_MANIFEST and not user_file(n)]
            unknown=[n for n in listed if n not in files]
            if unknown:raise ValueError('Unlisted ZIP file: '+unknown[0])
            for name in set(files)-set(listed):
                if not safe(root,name).is_file() or (old['files'].get(name)!=files[name] and not matches(safe(root,name),files[name])):
                    raise ValueError('Verified replacement missing: '+name)
            needed=sum(z.getinfo(n).file_size for n in listed)+64*1024*1024
            if shutil.disk_usage(root).free<needed:
                raise OSError(errno.ENOSPC,'Not enough disk space: %d MB required'%(needed//1048576+1))
            report_progress('변경 파일 준비 중...')
            plan=[]
            for name in sorted(listed):
                h=hashlib.sha256();staged=work/('%05d.new'%len(plan))
                with z.open(name) as source,staged.open('wb') as output:
                    for block in iter(lambda:source.read(1048576),b''):h.update(block);output.write(block)
                if h.hexdigest()!=files[name]:raise ValueError('File SHA256 mismatch: '+name)
                plan.append([name,files[name]])
            # The manifest goes last: it only ever describes replaced files.
            (work/('%05d.new'%len(plan))).write_bytes(data)
            plan.append([BUNDLE_MANIFEST,hashlib.sha256(data).hexdigest()])
        present={n.casefold() for n in files}
        removed=[n for n in old['files'] if n.casefold() not in present and not user_file(n)]
        created=[n for n,_ in plan if not os.path.lexists(target_path(root,n))]
        report_progress('설치본 교체 중...')
        write_json(home/JOURNAL,dict(work=work.name,version=target,files=plan,created=created,removed=removed))
        done=[];budget=[LOCK_WAIT]
        try:
            for index,(name,sha) in enumerate(plan):
                if name==BUNDLE_MANIFEST:_retire(root,work,removed,budget)
                done.append((index,name))
                try:_install(root,work,index,name,sha,budget)
                except OSError as exc:
                    exc.update_file=name
                    raise
        except BaseException:
            # Keep journal and files if anything is still held: launch resumes it.
            keep=True
            keep=not _rollback(root,work,done,set(created),removed)
            if not keep:remove(home/JOURNAL)
            raise
        committed=True
        remove(home/JOURNAL)
        log_update(root,'교체 완료 · 버전=%s 파일=%d 삭제=%d'%(new.get('app_version'),len(plan),len(removed)))
        return 'Applied and verified: '+str(new.get('app_version'))
    finally:
        # A process that dies above leaves journal + staged files for resume().
        if not keep:remove(work)
        if committed:
            for name in ('lock','cache'):remove(home/name)
            for stale in home.glob('work-*'):remove(stale)


def _install(root,work,index,name,sha,budget=None):
    target=root/BUNDLE_MANIFEST if name==BUNDLE_MANIFEST else target_path(root,name)
    if matches(target,sha):return
    target.parent.mkdir(parents=True,exist_ok=True)
    unlocked(lambda:replace_file(work/('%05d.new'%index),target,work/('%05d.old'%index)),budget)
    if not matches(target,sha):raise OSError(errno.EIO,'File changed right after installation')


def _retire(root,work,removed,budget):
    # Move only obsolete managed files. A restart can repeat this operation.
    for index,name in enumerate(removed):
        if user_file(name) or name==BUNDLE_MANIFEST:raise ValueError('Invalid removal')
        path=target_path(root,name);saved=work/('%05d.del'%index)
        if saved.exists() or not path.is_file() or linked(path):continue
        unlocked(lambda:os.replace(path,saved),budget)


def _rollback(root,work,done,created,removed):
    ok=True
    for index,name in reversed(done):
        if not _restore(root,work,index,name,name in created):ok=False
    for index,name in enumerate(removed):
        if user_file(name) or name==BUNDLE_MANIFEST:raise ValueError('Invalid removal')
        path=target_path(root,name);saved=work/('%05d.del'%index)
        if saved.exists():
            if os.path.lexists(path):ok=False;continue
            try:unlocked(lambda:os.replace(saved,path))
            except OSError:ok=False
    return ok


def _restore(root,work,index,name,created=False):
    """Undo one replacement, keeping the new file so it can still be resumed."""
    target=target_path(root,name);staged,saved=work/('%05d.new'%index),work/('%05d.old'%index)
    try:
        if created and not saved.exists() and not staged.exists() and target.is_file():
            unlocked(lambda:os.replace(target,staged))
            return True
        # Without an old copy the file was untouched or is new: nothing to undo.
        if not saved.exists() or staged.exists() and target.exists():return True
        if target.exists():unlocked(lambda:os.replace(target,staged))
        unlocked(lambda:os.replace(saved,target))
        return True
    except OSError as exc:
        log_update(root,'이전 파일 복원 실패 · '+name+' · '+type(exc).__name__);return False


def resume(install):
    """Finish a replacement whose process died. Safe to call at every launch."""
    root=managed_root(install);home=root/'.update'
    if not (home/JOURNAL).is_file() or linked(home):return False
    with mutex(request_mutex(root),180) as owned:
        # A live installer owns this mutex; wait for it and re-read its result.
        if not owned:raise RuntimeError('Update is still being installed')
        if not (home/JOURNAL).is_file():return False
        try:
            value=json.loads((home/JOURNAL).read_text(encoding='utf-8'))
            if not re.fullmatch('work-[0-9a-f]{8}',str(value['work'])):raise ValueError('Invalid journal')
            work=home/value['work'];plan=[(name,sha) for name,sha in value['files']]
            if linked(work):raise ValueError('Linked update workspace unsupported')
            created=set(value.get('created',()));removed=value.get('removed',());unavailable=[]
            if not plan or plan[-1][0]!=BUNDLE_MANIFEST or not created.issubset(n for n,_ in plan):
                raise ValueError('Invalid recovery plan')
            if removed:
                # Never use a journal alone as authority to remove unrelated files.
                if matches(root/BUNDLE_MANIFEST,plan[-1][1]):
                    removed=()  # The manifest was installed after all retirements.
                else:
                    old_files=installed_manifest(root)['files']
                    if any(n not in old_files for n in removed):raise ValueError('Unknown obsolete file')
            for index,(name,sha) in enumerate(plan):
                if user_file(name):raise ValueError('User files cannot be updated or deleted')
                target=root/BUNDLE_MANIFEST if name==BUNDLE_MANIFEST else target_path(root,name)
                if not matches(target,sha) and not matches(work/('%05d.new'%index),sha):unavailable.append(name)
            if unavailable:
                # Cannot go forward: return to the version that was replaced.
                if not _rollback(root,work,[(i,n) for i,(n,_) in enumerate(plan)],created,removed):
                    raise RuntimeError('Incomplete rollback; recovery files retained')
                raise ValueError('Staged file unavailable: '+unavailable[0])
            budget=[LOCK_WAIT]
            for index,(name,sha) in enumerate(plan):
                try:
                    if name==BUNDLE_MANIFEST:_retire(root,work,removed,budget)
                    _install(root,work,index,name,sha,budget)
                except OSError as exc:
                    # Still held by another program: the next launch continues here,
                    # and a new update may replace this journal at any time.
                    log_update(root,'중단된 업데이트 이어하기 보류 · '+name+' · '+failure_reason(exc));return False
        except (OSError,ValueError,KeyError,TypeError) as exc:
            # Keep nothing that could block: the next update compares real bytes.
            log_update(root,'중단된 업데이트 이어하기 실패 · '+type(exc).__name__+' '+str(getattr(exc,'strerror',None) or exc)[:200])
            remove(home/JOURNAL);return False
        remove(home/JOURNAL);remove(work);remove(home/'cache')
        log_update(root,'중단된 업데이트 이어서 완료 · 버전='+str(value.get('version')))
        return True


def _preserve_users(root,source):
    """Rescue missing user files before retiring a legacy backup or stage."""
    app=source/'DKB_Auto'
    if linked(source):raise ValueError('Linked backup unsupported')
    if not app.is_dir():return
    if linked(app):raise ValueError('Linked user folder')
    def fail(exc):raise exc
    for folder,folders,names in os.walk(app,onerror=fail):
        for leaf in folders:
            if linked(Path(folder,leaf)):raise ValueError('Linked backup folder')
        for leaf in names:
            path=Path(folder,leaf);name=path.relative_to(source).as_posix()
            if not user_file(name) or '__pycache__' in path.relative_to(source).parts:continue
            target=target_path(root,name)
            if os.path.lexists(target):continue
            if linked(path):raise ValueError('Linked user file')
            target.parent.mkdir(parents=True,exist_ok=True)
            temp=target.with_name('.restore-'+uuid.uuid4().hex)
            try:
                shutil.copy2(path,temp)
                # Windows rename refuses to overwrite newly saved settings.
                try:os.rename(temp,target)
                except FileExistsError:pass
            finally:remove(temp)


def salvage(install):
    """Return files that only an interrupted older updater still holds.

    Older versions moved whole folders between the installation, backup and
    stage. Put back what is missing, then the normal comparison repairs the rest.
    """
    root=managed_root(install);home=workspace(root)
    essential=('DKB_Auto','DKB_Auto_Updater','BIOL_Runtime','BIOL_Project_Base','DKB_Auto.exe',BUNDLE_MANIFEST)
    interrupted=(any((home/n).exists() for n in ('transaction.json','transaction.tmp'))
                 or any(not (root/n).exists() for n in essential))
    if interrupted:
        for source in (home/'backup',home/'stage'):
            if not source.is_dir() or linked(source):continue
            for child in list(source.iterdir()):
                if not os.path.lexists(root/child.name) and not linked(child):
                    unlocked(lambda:os.replace(child,root/child.name))
                    log_update(root,'중단된 이전 업데이트에서 복원 · '+child.name)
    for source in (home/'backup',home/'stage'):_preserve_users(root,source)
    for name in ('transaction.json','transaction.tmp','lock','stage','unbacked-update.json','unbacked-update.tmp'):
        remove(home/name)


def accept(install):
    """The new version is running: record it and drop everything it replaced."""
    root=managed_root(install)
    if not (root/BUNDLE_MANIFEST).is_file():return
    home=workspace(root)
    (home/'accepted.json').write_text(json.dumps({'manifest_sha256':digest(root/BUNDLE_MANIFEST)}),encoding='utf-8')
    if (home/JOURNAL).exists():return
    for source in (home/'backup',home/'stage'):_preserve_users(root,source)
    history=home/'history'
    if history.is_dir() and not linked(history):
        for source in sorted(history.iterdir(),key=lambda p:p.stat().st_mtime,reverse=True):
            if source.is_dir():_preserve_users(root,source)
    for path in (home/'backup',history,home/'stage',home/'cache',*home.glob('work-*')):remove(path)


def recover(install):
    """Offline part of recovery; repair() also replaces damaged files."""
    if resume(install):return 'Interrupted update completed'
    salvage(install)
    return 'Interrupted update files returned to the installation'


def finish(install):
    accept(install)
    return 'Update accepted; leftovers removed'


def repair(install):
    """Make an installation equal to the latest release, whatever state it is in."""
    root=Path(install).resolve()
    if (root/'DKB_Auto').is_dir() and not (root/'DKB_Auto/.git').exists():(root/'.update').mkdir(exist_ok=True)
    root=managed_root(root)
    if not bundled(root):raise ValueError('DKB installation not found')
    recover(root)
    prepared=prepare_update(root,repair=True)
    try:return apply(root,prepared['archive'],prepared['sha256'])
    finally:shutil.rmtree(prepared['download_dir'],ignore_errors=True)


# ------------------------------------------------------------------- transport

_cancel_event = None
_ssl_context = None


def update_ssl_context():
    """Keep OS trust and add the CA bundle already shipped in the Runtime."""
    global _ssl_context
    if _ssl_context is None:
        context=ssl.create_default_context()
        try:
            import certifi
            context.load_verify_locations(cafile=certifi.where())
        except (ImportError,OSError):
            pass  # The verified OS trust store alone is still sufficient.
        _ssl_context=context
    return _ssl_context

def set_cancel_event(event):
    """GUI-owned checks/downloads are cancelled when their owner exits."""
    global _cancel_event
    _cancel_event = event

# Shared only within one DKB updater process, including fresh backend imports.
# No credentials, user settings, persistent timer or installed files are stored.
_candidate=types.ModuleType('_biol_dkb_update_transport_v1')
_candidate.lock=threading.RLock();_candidate.cache=OrderedDict();_candidate.inflight={};_candidate.cooldown={};_candidate.jobs=set()
_shared=sys.modules.setdefault('_biol_dkb_update_transport_v1',_candidate)
_request_local=threading.local()
ATTEMPTS=6


class UpdateDeferred(RuntimeError):
    def __init__(self,stage,reason,wait=0):
        self.stage=stage;self.reason=reason;self.wait_seconds=max(0,float(wait))
        self.update_diagnostic=dict(protocol=1,stage=stage,reason=reason,
            temporary=reason in ('busy','deadline','server_cooldown'),retry_after_seconds=math.ceil(self.wait_seconds))
        super().__init__('Update '+stage+': '+reason+(' (retry after %.1fs)'%self.wait_seconds if wait else ''))


@contextmanager
def request_budget(seconds,stage):
    previous=getattr(_request_local,'deadline',None);prior_stage=getattr(_request_local,'stage',None)
    end=time.monotonic()+seconds
    _request_local.deadline=min(previous,end) if previous is not None else end
    _request_local.stage=stage
    try:yield
    finally:
        _request_local.deadline=previous;_request_local.stage=prior_stage


def remaining():
    end=getattr(_request_local,'deadline',None)
    return None if end is None else end-time.monotonic()


def network_timeout():
    base=15 if _cancel_event is not None else 60
    left=remaining()
    if left is None:return base
    if left<=0:raise UpdateDeferred(getattr(_request_local,'stage',None) or 'network','deadline')
    return max(.05,min(base,left))


def request_mutex(root):
    return 'Local\\DKB_Update_Request_'+hashlib.sha256(str(root).casefold().encode()).hexdigest()


def failure_reason(exc):
    cause=getattr(exc,'reason',None) if isinstance(exc,urllib.error.URLError) else exc
    if isinstance(exc,UpdateDeferred):return exc.reason
    if isinstance(exc,urllib.error.HTTPError):return 'http_'+str(exc.code)
    if isinstance(exc,InterruptedError):return 'cancelled'
    if isinstance(cause,TimeoutError):return 'timeout'
    if isinstance(cause,ssl.SSLError):return 'tls'
    if isinstance(exc,(ConnectionError,http.client.HTTPException,urllib.error.URLError)):return 'connection'
    if isinstance(exc,ValueError):return 'validation'
    if isinstance(exc,PermissionError):return 'file_locked'
    if isinstance(exc,OSError) and exc.errno==errno.ENOSPC:return 'disk_full'
    return type(exc).__name__


STAGES={'check':'업데이트 확인','repair':'복구','prepare':'업데이트 준비','apply':'파일 교체','discovery':'최신 버전 조회','index':'최신 버전 조회',
    'metadata':'업데이트 정보 다운로드','history':'이전 버전 정보 다운로드','archive':'업데이트 파일 다운로드',
    'archive_range':'복구 파일 다운로드','network':'서버 연결','handoff':'업데이트 인계','exit':'프로그램 종료','approval':'서버 승인','restart':'프로그램 재시작'}
REASONS={'busy':'다른 업데이트 작업 진행 중','deadline':'제한 시간 초과','server_cooldown':'서버 요청 제한 대기','timeout':'서버 응답 시간 초과',
    'connection':'인터넷 연결 실패','tls':'보안 연결(HTTPS) 실패','cancelled':'취소됨','validation':'파일 검증 실패',
    'file_locked':'다른 프로그램이 파일 사용 중이거나 쓰기 권한 없음','disk_full':'디스크 공간 부족'}


def failure_details(exc,stage,**extra):
    """Everything support needs, and never a URL, key, token or home folder."""
    # vars(): HTTPError without a body raises KeyError for unknown attributes.
    phase=getattr(_request_local,'network_stage',None) or vars(exc).get('stage') or stage
    detail=str(exc) if isinstance(exc,(ValueError,RuntimeError)) else str(getattr(exc,'strerror',None) or getattr(exc,'reason','') or '')
    detail=re.sub(r'https?://\S+|[A-Za-z]:\\\S+','[생략]',detail)
    result=dict(stage=phase,reason=failure_reason(exc),error=type(exc).__name__,detail=detail[:200],
        http=exc.code if isinstance(exc,urllib.error.HTTPError) else None,winerror=getattr(exc,'winerror',None),
        file=vars(exc).get('update_file'),retries=getattr(_request_local,'retries',0),
        **{k:v for k,v in getattr(_request_local,'versions',{}).items()})
    result.update(extra)
    return {k:v for k,v in result.items() if v not in (None,'')}


def describe_failure(value):
    """One short Korean line for the log, the user and Manager's status text."""
    reason=str(value.get('reason',''))
    if reason=='http_403' and value.get('stage') in ('discovery','index'):
        return '업데이트 승인 거절 · DKB 라이선스 및 등록 장치를 확인해 주세요.'
    text=STAGES.get(value.get('stage'),'업데이트')+' 실패 · '+(REASONS.get(reason) or ('서버 오류 HTTP '+reason[5:] if reason.startswith('http_') else value.get('detail') or reason))
    if value.get('file'):text+=' · '+str(value['file']).rsplit('/',1)[-1]
    if value.get('retries'):text+=' · 재시도 %d회'%value['retries']
    return text[:140]


def attach_failure(exc,stage,root=None):
    """Diagnostic understood by the server plus the full local record, once."""
    if 'update_failure' in vars(exc):return
    details=failure_details(exc,stage);exc.update_failure=details
    reason=details['reason'];wait=vars(exc).get('wait_seconds',0)
    if isinstance(exc,urllib.error.HTTPError):
        with _shared.lock:wait=max(wait,_shared.cooldown.get(urllib.parse.urlsplit(exc.filename or '').netloc,0)-time.monotonic())
    exc.update_diagnostic=dict(protocol=1,stage=details['stage'],reason=reason,
        temporary=reason in ('busy','deadline','server_cooldown','timeout','connection','http_408','http_429','http_500','http_502','http_503','http_504') or reason=='http_403' and wait>0,
        retry_after_seconds=max(0,math.ceil(wait)))
    logging.getLogger('project_gui.DKB').warning('업데이트 분석 · 작업=%s 단계=%s 원인=%s 재시도=%s',stage,details['stage'],reason,details['retries'],extra={'gui_suppress':True})
    if root is not None and reason!='cancelled':log_update(root,'실패 기록 '+json.dumps(details,ensure_ascii=False))


@contextmanager
def update_request(install,stage,seconds,wait=0):
    root=managed_root(install);key=str(root).casefold()
    prior_root=getattr(_request_local,'root',None)
    if prior_root==key:
        with request_budget(seconds,stage):yield
        return
    registered=False;end=time.monotonic()+wait
    _request_local.network_stage=None;_request_local.retries=0;_request_local.versions={}
    try:
        while not registered:
            with _shared.lock:
                if key not in _shared.jobs:_shared.jobs.add(key);registered=True
            if not registered:
                if time.monotonic()>=end:raise UpdateDeferred(stage,'busy')
                time.sleep(.2)
        with mutex(request_mutex(root),max(0,end-time.monotonic())) as owned:
            if not owned:raise UpdateDeferred(stage,'busy')
            _request_local.root=key
            _request_local.install=root
            _request_local.credentials=None
            with request_budget(seconds,stage):yield
    except Exception as exc:
        attach_failure(exc,stage,root if stage!='check' else None)
        raise
    finally:
        _request_local.root=prior_root;_request_local.network_stage=None
        _request_local.install=None;_request_local.credentials=None
        if registered:
            with _shared.lock:_shared.jobs.discard(key)


def download_checkpoint():
    if _cancel_event is not None and _cancel_event.is_set():
        raise InterruptedError('Update download cancelled')
    left=remaining()
    if left is not None and left<=0:raise UpdateDeferred(getattr(_request_local,'stage',None) or 'network','deadline')


def pause(seconds):
    if _cancel_event is not None:
        if _cancel_event.wait(seconds):download_checkpoint()
    else:time.sleep(seconds)


def transport_checkpoint(url):
    """Honor a known server cooldown: wait when it fits, else report it."""
    download_checkpoint()
    with _shared.lock:wait=_shared.cooldown.get(urllib.parse.urlsplit(url).netloc,0)-time.monotonic()
    if wait<=0:return
    left=remaining()
    if left is None or wait>=left:
        raise UpdateDeferred(getattr(_request_local,'stage',None) or 'network','server_cooldown',wait)
    report_progress('업데이트 서버 요청 제한 · 자동 대기')
    pause(wait);download_checkpoint()


def server_delay(exc):
    """Seconds the server asked for, or None when it gave no instruction."""
    headers=exc.headers or {};value=headers.get('Retry-After')
    try:
        if value is not None:
            try:return max(0,float(value))
            except ValueError:return max(0,parsedate_to_datetime(value).timestamp()-time.time())
        if headers.get('X-RateLimit-Remaining')=='0':
            return max(0,float(headers['X-RateLimit-Reset'])-time.time())
    except (ValueError,TypeError,KeyError,OverflowError):pass
    return None


def retry_download(operation,*,index_swap=False,source_url=None):
    """Bounded retries for anything temporary; validation is never retried here."""
    attempt=waits=0
    while True:
        download_checkpoint()
        try:return operation()
        except InterruptedError:raise
        except (OSError,http.client.HTTPException) as exc:
            # Cancellation wins; an expired deadline must not hide this failure.
            if _cancel_event is not None and _cancel_event.is_set():download_checkpoint()
            cause=getattr(exc,'reason',exc)
            asked=None
            if isinstance(exc,urllib.error.HTTPError):
                asked=server_delay(exc)
                if not (exc.code in (408,429,500,502,503,504) or index_swap and exc.code==404
                        or exc.code==403 and asked is not None):raise
                if exc.code==429 and asked is None:asked=60
            elif isinstance(cause,ssl.SSLCertVerificationError):raise
            delay=max(min(30,2**(attempt+waits)),asked or 0)
            if asked is not None and getattr(_request_local,'root',None) is not None:
                origins={urllib.parse.urlsplit(u).netloc for u in (exc.filename,source_url) if u}
                with _shared.lock:
                    for origin in origins:_shared.cooldown[origin]=max(_shared.cooldown.get(origin,0),time.monotonic()+delay)
            # Waiting as long as the server asked is not a failed attempt, but it
            # is bounded as well.
            if asked and waits<ATTEMPTS:waits+=1
            else:attempt+=1
            if attempt==ATTEMPTS:raise
            left=remaining()
            if (left is not None and delay>=left) or (left is None and delay>60):
                if asked is not None and left is not None and delay<=60:
                    raise UpdateDeferred(getattr(_request_local,'stage',None) or 'network','server_cooldown',delay) from exc
                raise
            # Many PCs share one public IP: never let them all return together, and
            # spread wider each time the limit is hit again.
            jittered=delay+random.uniform(0,max(1,min(120,delay*(attempt+waits)/2)))
            delay=jittered if left is None else min(jittered,max(delay,left-1))
            if isinstance(exc,urllib.error.HTTPError) and exc.fp is not None:exc.close()
            _request_local.retries=getattr(_request_local,'retries',0)+1
            report_progress('업데이트 서버 응답 지연·연결 끊김 · 자동 재시도 '+str(attempt+waits)+'회')
            pause(delay)
            left=remaining()
            # A slow response or overslept retry must not hide the last I/O failure.
            if left is not None and left<=0:raise


ASSET_GATEWAY='https://15-165-186-48.sslip.io/api/dkb/update/asset'


IDENTITY_SHA256='75520c815601f3a12072c51d3cf79954f540c13abf06544df63708f64e9c1217'
# Compressed, byte-identical copy of the pinned 1.1.0 identity module for standalone repair.
_RESCUE_IDENTITY=(
    'eNqlF21v2kb4e6T8h1sUyUYCJ03WrqVjGgHT0lJgAVJ1WWYd9gHX2j7r7gyhaf77nsfvENpNmr/Y99zz/u6Tk5NRpLkIqU9WVHob'
    'KhkRc8XkmiKYiNDfviYhWzNJYsU8QhXRK0Z87rJQMRJQd8VD5nDPOj46PurQUITcBW48iHwWsFAnfJpkMhoQGYeaB+zMY2sgBxq4'
    '5nrrrC+taGuRKfB9N5scH0VSfGaudjJ84opoS4JYaSJZQHlI5lvNGik5yLLIUJCIScWVBhDJ+RIXlGOg18nJyfHRQoqAOM4i1rFk'
    'joMKCqkJDUOR6qjQgAy6omrl83lx/qxEWByEyrhFVCNWzmoMxwJJsuJTxXOwyGVKlaBt+a1XklGPh8sCEoMLhcc8qmkJi7mHCjq+'
    'cL+QVkllDQBg1uDGFUEUa4hRi/SorxiC0AOeswA8JiPJwTst8FaId+NBu2O/HQ269vUEoGDRVwypNs3jIwKPMRu+H44+Do06MYaj'
    'oZ28Z4NB8m6n0Gl7PB70O+2rQXLdtXvt2WA6mV73h2+MesZn8mkytT9M7Ot+ezCcfbiyrxF3Orqye/3BwO5efRrZHxCUvYDtZGx3'
    '+r2+3S2YoKybdn+Qi+oPb9qDfhc/9zlftSf21ah93d29yBg9u7j8+fmLX16+QtTznVNxOK8Yg5+zIRz6w1SdWg3jcHzksQVxQiED'
    '6vOvzFxw5nt1sqZ+zGrNVBhfEMguwhUPlaahy8zkuk6UljkOPpJBUobEMFJQggQhMYhhfRY8NCsJYZUSjWHvfcfIRVpxBDVg1iwV'
    '+VybqCXywqSgLoZdMgsy0ZTG7d/txp/njVd3aFpBX2hsoso5mZDFJ9Tdbs7Anc/C1KQa+Y1cPH9RmoQPIGA+ZQxq5NcWeTDOjcfD'
    'Fz3j8Qc+AcUSD5MW+EUFcy6UgzVhVEi03DZ3NciYgLtNRLZms343VdgCGI9M4+HRqOW+wofduyzS5AZxbCmFPMwxVys7JizLtKjU'
    'WypN5ZZBK3oLvYVQDb6j0NH0RiA198r+61LNlkJypl4TVJhQHyoWsghCoOLFgrscGpyVdDXkWRCCFx9T0AI8nLoLombu+AtiPqeK'
    'zQVQOdDoOfURFq22Cpup43H1JYfvxINuQEBqjbWE6GUJf3tX8R5EqZLsQPIk1UtWt/C62yHdq5WE3PShq9eJjmGc1PYZuQIafYie'
    'zyFFdWAXVNA4mWc+rBN/cM0CdAdKxzRfk2brQAEjWq32WNvTLGe7p0Hu+9uE+g6ElqhF4mKV5IiQ7OTiaZqnPTmxqRihrWTsWF4c'
    'RMosKR4MBU09oEaTGDnXRiXjGutLDGh+BWj552O95IK+cb6wrWpNZdKRWEQl1UKqlmnUkUHTqNUJTAQcl1S5nKeYKYvaTvpn49JS'
    'KwpNwCxMsFiIfcs0Yr1ovIRCs1bs3uNLprSZdVHnj5l9/Qnbk4E1dZrUXNvFgTyWbMEksEh64USLCBBuOzCphc/ums1RrGHe2SgC'
    'rMeMmmxhAwisKbvX1mzae5nfAXLINubpAsciCD6VgP07Fgu0DPJATqVVKRG8M98w3ejwoJ8lI/nIw8sLp5OOWJkKGkvhxdAZv5Ge'
    'kDaM2sZojosLcLzF9gKCT52k55DHGnnEwnZXZEfsfin+QPYVoF4h6r/ImySMhnEwh53te3IPlfsPZHcBqyv5mv0P2eD0bwSiB6uk'
    'norGO8ht0kCHymQzSsJfzFVX+D5wNyuTFHYmK/KphloOyE+QERtUzXhaS3kTZPfMjTWd+5g/Jm5nplCQkmsuoaywhRlpHK+F0JDx'
    '0ug0/wJ7PbFRRnUmlM8ZyUguL84yzLHYQD6smO+frZ9Z52cRnhWeLVDAKApFxT5O4XIZtGC9rZQ1etEsVYbaMxpDMRBLYaSfkG0L'
    '7rPsFPZDyEOYnhCUBASeDGiI/T0tqbtqsWuoglZFdNe+wVUOu7MnYl29GvfHdgJnUh4iqYxb2M2R+HmduLCMYskufLpULXAt1WBN'
    'SQ0Kdq7t9tR2hiPnY3/YHX0ERc9ru90Egpz6yUojib3j++HNt6SkSfqCesrMqFOjLI9Vmk9D8WUR1OrU3ptZ2YLmcdxLGLSLRF6e'
    'l3knrW7U8PtiVsb7CEb1XMQhrGsErJ8znPWuz5M/k5BrjsMhcdZrsqDch/aqSDr2cVfHH6wNJk8x3pe+mENxFus9BPjpWp+ibrhe'
    'keQPoflksBb0exPs6dKEz+E/h+peU5boXqVkG5SdvPDf779yL2dg/sA99f3D+pU/OziWnmTJQR/9A8qqjDs='
)


def _identity_bytes(root):
    import base64,zlib
    for folder in ('BIOL_Project_Base','BIOL_Runtime'):
        path=root/folder/'1.1.0/code/biol_base/device_identity_v3.py'
        try:
            with path.open('rb') as f:data=f.read(65536)
        except OSError:continue
        if hashlib.sha256(data).hexdigest()==IDENTITY_SHA256:return data
    data=zlib.decompress(base64.b64decode(_RESCUE_IDENTITY,validate=True))
    if hashlib.sha256(data).hexdigest()!=IDENTITY_SHA256:
        raise ValueError('DKB device module integrity failure')
    return data


def _device_proof(root):
    # GUI reuses the hardware observation from license_entry. Standalone repair
    # may run elevated, so never import arbitrary code from the install directory.
    hardware=sys.modules.get('biol_base.device_identity_v3')
    if hardware is None:
        import types
        hardware=types.ModuleType('dkb_verified_identity')
        exec(compile(_identity_bytes(root),'<DKB verified device identity>','exec'),hardware.__dict__)
    proof=hardware.hardware_fingerprint_v3()
    if proof:return proof
    # Same single-category fallback as project_adapter.license_identity.
    values=hardware._collect()
    fields={}
    for field in ('smbios_uuid','baseboard_serial','physical_disk_serial'):
        raw=values.get(field,[])
        if isinstance(raw,str):raw=[raw]
        if not isinstance(raw,(list,tuple)):continue
        valid=sorted({x for v in raw if (x:=hardware._normalize(field,v))})
        if valid:fields[field]=valid
    if not fields:raise ValueError('DKB 장치 인증 정보를 확인해 주세요.')
    body=json.dumps(dict(schema='hardware-fingerprint-v3',hardware=fields),sort_keys=True,separators=(',',':'))
    return hashlib.sha256(body.encode()).hexdigest()


def _credentials():
    if getattr(_request_local,'credentials',None):return _request_local.credentials
    root=getattr(_request_local,'install',None)
    if root is None:raise ValueError('DKB update session required')
    app=root/'DKB_Auto' if bundled(root) else root
    try:
        key=json.loads((app/'license.dat').read_text(encoding='utf-8-sig'))['license_key']
        key=key.replace('\u200b','').strip()
        if not 12<=len(key)<=128:raise ValueError()
    except (OSError,ValueError,AttributeError,KeyError,TypeError):
        raise ValueError('DKB 라이선스 인증 후 업데이트해 주세요.') from None
    credentials=dict(license_key=key,hardware=_device_proof(root),
                     channel=_request_local.versions.get('channel','STABLE'))
    _request_local.credentials=credentials
    return credentials


def _asset_request(url,headers):
    # Old manifest URLs are identifiers only. Never send credentials to those URLs.
    parsed=urllib.parse.urlsplit(url)
    prefix='/'+STABLE_REPOSITORY+'/releases/download/'
    if url==LATEST_RELEASE:
        tag,name='latest','release.json'
    elif parsed.scheme=='https' and parsed.netloc=='github.com' and parsed.path.startswith(prefix):
        tag,name=parsed.path[len(prefix):].split('/',1)
        name=urllib.parse.unquote(name)
        if tag=='installer-stable':
            match=re.fullmatch(r'DKB_Auto-([0-9]+\.[0-9]+\.[0-9]+)\.zip',name)
            if not match:raise ValueError('Invalid DKB repair asset')
            tag,name='v'+match[1],'DKB_Auto.zip'
    else:raise ValueError('Unexpected DKB asset source')
    if not re.fullmatch(r'[a-zA-Z0-9_.-]+',name):raise ValueError('Invalid DKB asset')
    body=json.dumps(dict(_credentials(),tag=tag,name=name)).encode()
    return urllib.request.Request(ASSET_GATEWAY,data=body,headers={**headers,'Content-Type':'application/json',
                                  'Cache-Control':'no-store'})


def _download_uncached(url):
    if urllib.parse.urlparse(url).scheme != 'https':
        raise ValueError('HTTPS download required')
    parsed=urllib.parse.urlsplit(url)
    mutable_index=(parsed.hostname=='github.com' and re.fullmatch(
        '/'+re.escape(STABLE_REPOSITORY)+r'/releases/download/v\d+\.\d+\.\d+/DEV_index\.json',parsed.path) is not None)
    def request():
        transport_checkpoint(url)
        request_url=url
        headers={'User-Agent':'BIOL-DKB-Updater/1.0','Accept':'application/vnd.github+json'}
        if mutable_index:
            # A mutable release index can retain a failing/expired redirect in
            # intermediate caches. Refresh only this exact official endpoint,
            # on every bounded retry; all downstream hash checks still apply.
            query=[(k,v) for k,v in urllib.parse.parse_qsl(parsed.query,keep_blank_values=True) if k!='_biol_index']
            query.append(('_biol_index',uuid.uuid4().hex))
            request_url=urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(query)))
        if mutable_index or url==LATEST_RELEASE:
            headers.update({'Accept':'application/octet-stream','Cache-Control':'no-cache','Pragma':'no-cache'})
        req=_asset_request(request_url,headers)
        with urllib.request.urlopen(req, timeout=network_timeout(),context=update_ssl_context()) as response:
            if urllib.parse.urlparse(response.url).scheme != 'https':
                raise ValueError('Insecure redirect rejected')
            chunks=[]
            while True:
                download_checkpoint()
                chunk=response.read(65536)
                if not chunk:break
                chunks.append(chunk)
            data=b''.join(chunks);length=(getattr(response,'headers',None) or {}).get('Content-Length')
            if str(length or '').isdigit() and len(data)<int(length):raise http.client.IncompleteRead(data,int(length)-len(data))
            return data
    return retry_download(request,index_swap=mutable_index,source_url=url)


def download(url):
    parsed=urllib.parse.urlsplit(url)
    _request_local.network_stage=('index' if parsed.path.endswith('/DEV_index.json') else
        'discovery' if url==LATEST_RELEASE else
        'archive' if parsed.path.endswith('.zip') else
        'history' if parsed.hostname=='api.github.com' else 'metadata')
    metadata=parsed.path.endswith('.json') or (parsed.hostname=='api.github.com' and '/releases' in parsed.path)
    if not metadata or getattr(_request_local,'root',None) is None:return _download_uncached(url)
    # Versioned assets are immutable and hash-checked by every caller.
    ttl=(3 if parsed.path.endswith('/DEV_index.json') else 30 if url==LATEST_RELEASE else
         1800 if '/releases/download/v' in parsed.path else 120)
    owner=False
    while True:
        download_checkpoint()
        with _shared.lock:
            entry=_shared.cache.get(url)
            if entry and time.monotonic()-entry[0]<ttl:
                _shared.cache.move_to_end(url);return entry[1]
            event=_shared.inflight.get(url)
            if event is None:event=_shared.inflight[url]=threading.Event();owner=True
        if owner:break
        event.wait(min(.1,network_timeout()))
    try:
        data=_download_uncached(url)
        try:json.loads(data);valid_json=True
        except (ValueError,UnicodeError):valid_json=False
        if valid_json and len(data)<=16*1024*1024:
            with _shared.lock:
                _shared.cache[url]=(time.monotonic(),data)
                while len(_shared.cache)>32 or sum(len(v[1]) for v in _shared.cache.values())>16*1024*1024:
                    _shared.cache.popitem(last=False)
        return data
    finally:
        with _shared.lock:
            _shared.inflight.pop(url,None);event.set()


def download_verified(url,sha,message):
    """A proxy can corrupt or truncate a transfer: fetch again before refusing."""
    for attempt in range(3):
        data=download(url)
        if hashlib.sha256(data).hexdigest()==sha:return data
        with _shared.lock:_shared.cache.pop(url,None)
        if attempt<2:
            _request_local.retries=getattr(_request_local,'retries',0)+1
            report_progress('다운로드 파일 손상 · 다시 받는 중');pause(1+attempt)
    raise ValueError(message)


def version_key(value):
    match=re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)(?:-([A-Za-z0-9.-]+))?(?:\+[A-Za-z0-9.-]+)?',str(value))
    if not match:raise ValueError('Invalid project release version')
    suffix=match[4]
    pre=(1,) if suffix is None else (0,tuple((0,int(v)) if v.isdigit() else (1,v) for v in suffix.split('.')))
    return (int(match[1]),int(match[2]),int(match[3]),pre)


class RemoteDelta(io.RawIOBase):
    """Random access to a published ZIP; only the needed parts are transferred."""
    BLOCK=64*1024
    CHUNK=8*1024*1024
    def __init__(self,url):
        super().__init__()
        if urllib.parse.urlparse(url).scheme!='https':raise ValueError('HTTPS required')
        self.url=url;self.resolved=None;self.position=0;self.length=None;self.buffer=(0,b'')
        self._range(0,0)
        self._load(max(0,self.length-self.BLOCK),self.length)

    def _range(self,start,end):
        _request_local.network_stage='archive_range'
        def request():
            # Reuse the resolved storage address: every visit to the release page
            # counts against the request limit shared by all PCs on one IP.
            url=self.resolved or self.url
            transport_checkpoint(url)
            headers={'User-Agent':'BIOL-DKB-Updater/1.0',
                     'Range':f'bytes={start}-{end}','Accept-Encoding':'identity'}
            req=(urllib.request.Request(url,headers=headers) if self.resolved
                 else _asset_request(url,headers))
            try:response=urllib.request.urlopen(req,timeout=network_timeout(),context=update_ssl_context())
            except urllib.error.HTTPError as exc:
                if self.resolved and exc.code in (400,401,403,404,410):
                    self.resolved=None;raise ConnectionError('Storage address expired') from exc
                raise
            with response:
                if urllib.parse.urlparse(response.url).scheme!='https':raise ValueError('Insecure redirect')
                match=re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)',response.headers.get('Content-Range',''))
                if response.status!=206 or not match or (int(match[1]),int(match[2]))!=(start,end):
                    raise RuntimeError('Delta server does not support selective download; Full download refused')
                length=int(match[3])
                if self.length is not None and self.length!=length:raise ValueError('Remote delta changed')
                data=response.read(end-start+2)
                download_checkpoint()
                if len(data)<end-start+1:raise http.client.IncompleteRead(data,end-start+1-len(data))
                if len(data)>end-start+1:raise ValueError('Invalid delta range length')
                self.length=length
                self.resolved=response.url if response.url!=ASSET_GATEWAY else None
                return data
        return retry_download(request,source_url=self.url)

    def _load(self,start,end):
        end=min(end,self.length,start+self.CHUNK)
        self.buffer=(start,self._range(start,end-1) if end>start else b'')

    def seekable(self):return True
    def readable(self):return True
    def tell(self):return self.position
    def seek(self,offset,whence=0):
        position=offset if whence==0 else self.position+offset if whence==1 else self.length+offset
        if position<0:raise ValueError('Negative ZIP offset')
        self.position=position;return position
    def read(self,size=-1):
        end=self.length if size<0 else min(self.length,self.position+size)
        parts=[]
        while self.position<end:
            start,data=self.buffer
            if not start<=self.position<start+len(data):
                self._load(self.position,max(end,self.position+self.BLOCK));continue
            piece=data[self.position-start:end-start]
            parts.append(piece);self.position+=len(piece)
        return b''.join(parts)


STABLE_REPOSITORY='stupid42sr-lang/DKB_Auto_Updater'
LATEST_RELEASE='https://github.com/'+STABLE_REPOSITORY+'/releases/latest/download/release.json'
# The release automation publishes a complete payload of every STABLE version
# here for the online installer. Its files repair any installation.
INSTALLER_PAYLOAD='https://github.com/'+STABLE_REPOSITORY+'/releases/download/installer-stable/DKB_Auto-%s.zip'
# Existing DEV anchor verified as published/non-prerelease; publication still
# checks it through the authenticated publisher. Avoid one anonymous API call
# per PC to recheck this immutable, explicitly pinned release identity.
VERIFIED_DEV_ANCHORS={'v0.6.12':413494923}


def stable_history(cfg,meta=None,release=None):
    if meta and meta.get('history_catalog'):
        record=meta['history_catalog'];name=record.get('name')
        if name!='DKB_history.json' or not re.fullmatch('[0-9a-f]{64}',str(record.get('sha256',''))):
            raise ValueError('Invalid stable history catalog identity')
        tag=meta['tag']
        url='https://github.com/'+cfg['repository']+'/releases/download/'+tag+'/'+name
        data=download(url)
        if hashlib.sha256(data).hexdigest()!=record['sha256']:raise ValueError('History catalog SHA256 mismatch')
        catalog=json.loads(data)
        if (catalog.get('contract')!='dkb-stable-history-v1' or catalog.get('repository')!=cfg['repository']
                or not isinstance(catalog.get('releases'),list) or len(catalog['releases'])>2000):
            raise ValueError('Invalid stable history catalog')
        result=[];seen=set()
        for item in catalog['releases']:
            tag=item.get('tag_name','')
            if (not re.fullmatch(r'v?\d+\.\d+\.\d+',tag) or tag in seen
                    or item.get('draft') is not False or item.get('prerelease') is not False):
                raise ValueError('Invalid history release channel')
            seen.add(tag);base='https://github.com/'+cfg['repository']+'/releases/download/'+tag+'/'
            for asset in item['assets']:
                n=asset['name']
                if not isinstance(n,str) or Path(n).name!=n or '/' in n or '\\' in n or asset['browser_download_url']!=base+urllib.parse.quote(n,safe=''):
                    raise ValueError('Invalid history asset URL')
            result.append(item)
        if release is not None and release['tag_name'] not in seen:result.append(release)
        return result
    logging.getLogger('project_gui.DKB').info('업데이트 분석 · 단계=legacy_history_api · 공개본 카탈로그 없음',extra={'gui_suppress':True})
    return _legacy_stable_history(cfg)


def _legacy_stable_history(cfg):
    releases=json.loads(download('https://api.github.com/repos/'+cfg['repository']+'/releases?per_page=100'))
    return [r for r in releases if not r['draft'] and not r['prerelease']
            and re.fullmatch(r'v?\d+\.\d+\.\d+',r['tag_name'])]

def public_release(tag,names=('release.json','package-manifest.json')):
    if not re.fullmatch(r'v?\d+\.\d+\.\d+',str(tag)):raise ValueError('Invalid STABLE release tag')
    base='https://github.com/'+STABLE_REPOSITORY+'/releases/download/'+tag+'/'
    return dict(tag_name=tag,public_asset_base=base,assets=[dict(name=n,browser_download_url=base+n) for n in names])


def stable_latest(cfg):
    """One direct asset request; no REST quota and no release web page."""
    data=download(LATEST_RELEASE)
    release=public_release(json.loads(data).get('tag'))
    # The same published file under its permanent address: do not fetch it twice.
    with _shared.lock:_shared.cache.setdefault(release['assets'][0]['browser_download_url'],(time.monotonic(),data))
    return [release]


def public_assets(release,meta):
    assets={a['name']:a['browser_download_url'] for a in release['assets']}
    if release.get('public_asset_base'):
        for role in ('delta','full'):
            if not meta.get(role):continue
            name=meta[role]['name']
            if not isinstance(name,str) or not name or Path(name).name!=name or '/' in name or '\\' in name:
                raise ValueError('Invalid public release asset name')
            assets[name]=release['public_asset_base']+urllib.parse.quote(name,safe='')
    return assets


def dev_releases(cfg):
    anchor=cfg.get('dev_anchor_tag','')
    if not re.fullmatch(r'v\d+\.\d+\.\d+',anchor):raise ValueError('Invalid DEV anchor')
    base='https://github.com/'+STABLE_REPOSITORY+'/releases/download/'+anchor+'/'
    if anchor not in VERIFIED_DEV_ANCHORS:
        actual=json.loads(download('https://api.github.com/repos/'+STABLE_REPOSITORY+'/releases/tags/'+anchor))
        if actual['tag_name']!=anchor or actual['draft'] or actual['prerelease']:
            raise ValueError('DEV anchor is not an existing published STABLE release')
    index=json.loads(download(base+'DEV_index.json'))
    if (index.get('contract')!='dkb-dev-assets-v1' or index.get('repository')!=STABLE_REPOSITORY
            or index.get('anchor_tag')!=anchor or not isinstance(index.get('builds'),list)
            or not 1<=len(index['builds'])<=1000):
        raise ValueError('Invalid DEV index')
    leaves={'release.json':'release.json','package-manifest.json':'package-manifest.json',
            'update.zip':'Update.zip','full.zip':'Auto.zip','SHA256SUMS.txt':'SHA256SUMS.txt'}
    result=[];seen=set()
    for item in index['builds']:
        version=item['version']
        if not re.fullmatch(r'\d+\.\d+\.\d+-dev\.[1-9]\d*',version) or version in seen:
            raise ValueError('Invalid/duplicate DEV version')
        seen.add(version);records=item['assets']
        if not {'release.json','package-manifest.json','update.zip','SHA256SUMS.txt'}<=records.keys():
            raise ValueError('Incomplete DEV asset index')
        assets=[]
        for role,entry in records.items():
            if (role not in leaves or entry['name']!='DEV_'+version+'_'+leaves[role]
                    or not re.fullmatch(r'[0-9a-f]{64}',entry['sha256'])):
                raise ValueError('Non-DEV asset or invalid DEV hash')
            url=base+urllib.parse.quote(entry['name'],safe='')
            assets.append(dict(name=entry['name'],browser_download_url=url))
            if role in ('release.json','package-manifest.json'):
                assets.append(dict(name=role,browser_download_url=url))
        result.append(dict(tag_name='v'+version,assets=assets,dev_record=item))
    if index.get('latest')!=max(seen,key=version_key):raise ValueError('DEV latest version mismatch')
    return result


def verify_dev_documents(release,cfg,meta_data,manifest_data,meta):
    if cfg.get('channel')!='DEV':return
    item=release['dev_record'];records=item['assets']
    if (hashlib.sha256(meta_data).hexdigest()!=records['release.json']['sha256']
            or hashlib.sha256(manifest_data).hexdigest()!=records['package-manifest.json']['sha256']
            or meta.get('update_channel')!='DEV' or meta.get('version')!=item['version']
            or meta.get('dev_anchor_tag')!=cfg['dev_anchor_tag']
            or meta.get('dev_assets')!={role:entry['name'] for role,entry in records.items()}
            or meta['delta']['name']!=records['update.zip']['name']
            or meta['delta']['sha256']!=records['update.zip']['sha256']):
        raise ValueError('DEV index/manifest/release identity or SHA256 mismatch')
    if bool(meta.get('full'))!=('full.zip' in records):raise ValueError('DEV Full identity mismatch')
    if 'full.zip' in records and (meta['full']['name']!=records['full.zip']['name']
                                or meta['full']['sha256']!=records['full.zip']['sha256']):
        raise ValueError('DEV Full SHA256 identity mismatch')


def update_source(install):
    cfg=json.loads(Path(__file__).with_name('update-config.json').read_text(encoding='utf-8'))
    if (cfg.get('contract')!='biol-project-update-source-v1'
            or cfg.get('project')!='DKB' or cfg.get('repository')!=STABLE_REPOSITORY):
        raise ValueError('Unexpected update source')
    # Ignore legacy allow_prerelease=true: DEV is selected only through its index.
    cfg=dict(cfg,repository=STABLE_REPOSITORY,allow_prerelease=False,channel='STABLE')
    root=managed_root(install)
    app=root/'DKB_Auto' if bundled(root) else Path(install)
    try:
        choice=json.loads((app/'settings/update-channel.json').read_text(encoding='utf-8-sig'))
        if choice.get('contract')!='dkb-update-channel-v1' or choice.get('channel')!='DEV':return cfg
        if not re.fullmatch(r'v\d+\.\d+\.\d+',cfg.get('dev_anchor_tag','')):return cfg
        return dict(cfg,channel='DEV')
    except (OSError,ValueError,TypeError,AttributeError):pass
    return cfg


def inspect_release(install):
    with update_request(install,'check',120):return _inspect_release(install)


def _inspect_release(install):
    """Read-only structured check; safe while the app holds its instance mutex."""
    cfg = update_source(install)
    root=managed_root(install);old=installed_manifest(root);current=installed_version(root)
    if old['project'] != cfg['project']:raise ValueError('Install project mismatch')
    _request_local.versions=dict(current_version=current,channel=cfg['channel'])
    # Small independent jitter spreads simultaneous fleet checks without a
    # shared service, lock, token, timer or background worker.
    pause(random.uniform(0,2))
    choices=dev_releases(cfg) if cfg['channel']=='DEV' else stable_latest(cfg)
    if not choices:raise ValueError('No permitted published release')
    release=max(choices,key=lambda r:version_key(r['tag_name']))
    links={a['name']:a['browser_download_url'] for a in release['assets']}
    meta_data=download(links['release.json']);meta=json.loads(meta_data)
    if (meta.get('contract'),meta.get('project'),meta.get('repository'),meta.get('tag'))!=(
            'biol-project-update-v1',cfg['project'],cfg['repository'],release['tag_name']):
        raise ValueError('Release identity mismatch')
    if version_key(meta['version'])!=version_key(release['tag_name']):raise ValueError('Release version mismatch')
    _request_local.versions['target_version']=meta['version']
    manifest_data=download_verified(links['package-manifest.json'],meta['package_manifest_sha256'],'Release manifest SHA256 mismatch')
    verify_dev_documents(release,cfg,meta_data,manifest_data,meta)
    new=json.loads(manifest_data)
    if new.get('project')!=cfg['project'] or new.get('runtime_version')!=meta['runtime_version']:
        raise ValueError('Release manifest identity mismatch')
    result=dict(version=meta['version'],current_version=current,metadata=meta,assets=public_assets(release,meta),
                update_source=cfg,release_source=release,release_choices=choices,
                manifest_sha256=meta['package_manifest_sha256'],target_manifest=new)
    if version_key(meta['version'])<=version_key(current):return dict(result,state='current')
    if not bundled(root):return dict(result,state='full_install_required')
    bundle_manifest(manifest_data)
    return dict(result,state='available')


def prepare_update(install,offer=None,*,repair=False,spread=0):
    """Download and verify exactly the files that differ from the target release.

    `offer` is an inspect_release() result the user/Manager already approved; a
    newer release published meanwhile neither replaces nor cancels it.
    """
    with update_request(install,'prepare',1200):
        if spread:pause(random.uniform(0,spread))
        root=managed_root(install);cfg=update_source(install)
        if (offer and offer.get('state')=='available' and offer.get('target_manifest')
                and offer['update_source']==cfg and offer['current_version']==installed_version(root)):
            result=dict(offer)
            _request_local.versions=dict(current_version=offer['current_version'],target_version=offer['version'],channel=cfg['channel'])
        else:result=_inspect_release(root)
        latest=result['version']==installed_version(root)
        if result['state']!='available' and not (repair and result['state']=='current' and latest):
            raise ValueError('Project update is not applicable: '+result['state'])
        log_update(root,'준비 시작 · 현재=%s 대상=%s 채널=%s'%(result['current_version'],result['version'],cfg['channel']))
        return _prepare_files(root,cfg,result,repair=repair)


def differing_files(root,files):
    """One pass over real bytes: no baseline, journal or old manifest is trusted."""
    def differs(item):
        download_checkpoint_worker()
        return None if matches(safe(root,item[0]),item[1]) else item
    cancel=_cancel_event
    def download_checkpoint_worker():
        if cancel is not None and cancel.is_set():raise InterruptedError('Update download cancelled')
    with ThreadPoolExecutor(4) as pool:found=[item for item in pool.map(differs,sorted(files.items())) if item]
    download_checkpoint()
    return dict(found)


def _prepare_files(root,cfg,result,*,repair=False):
    old=installed_manifest(root);meta=result['metadata']
    data=download_verified(result['assets']['package-manifest.json'],result['manifest_sha256'],'Release manifest SHA256 mismatch')
    target=bundle_manifest(data)
    if target.get('app_version')!=result['version']:raise ValueError('Target version mismatch')
    files=target['files']
    report_progress('설치 파일 확인 중...')
    needed=differing_files(root,files)
    damaged=[n for n in needed if old['files'].get(n)==files[n]]
    if damaged:log_update(root,'손상·누락 파일 %d개 자동 복구 · %s'%(len(damaged),', '.join(damaged[:5])))
    folder=Path(tempfile.mkdtemp(prefix='biol-project-delta-'));archive=folder/'update.zip'
    cache=root/'.update/cache';problems=[]
    try:
        # Payloads are already compressed for transfer; storing avoids redoing it.
        with zipfile.ZipFile(archive,'w',zipfile.ZIP_STORED) as output:
            def take(name,content,*,keep=False):
                if name not in needed or hashlib.sha256(content).hexdigest()!=needed[name]:return False
                output.writestr(name,content)
                if keep and len(content)>=262144:
                    # A retry after a dropped connection resumes from here.
                    try:
                        if not linked(cache.parent) and not linked(cache):
                            cache.mkdir(parents=True,exist_ok=True);(cache/needed[name]).write_bytes(content)
                    except OSError:pass
                del needed[name];return True
            if cache.is_dir() and not linked(cache):
                for name,sha in list(needed.items()):
                    if matches(cache/sha,sha):take(name,(cache/sha).read_bytes())
            for source in payload_sources(result,cfg):
                if not needed:break
                try:source(needed,take)
                except (InterruptedError,UpdateDeferred):raise
                except Exception as exc:
                    if isinstance(exc,urllib.error.HTTPError) and exc.code in (401,403) and exc.url==ASSET_GATEWAY:
                        raise
                    # Another published source may still hold the same verified file.
                    problems.append(exc);log_update(root,'다운로드 경로 실패 · 다음 경로 시도 · '+failure_reason(exc))
            if needed:
                missing=sorted(needed)
                error=problems[0] if problems else ValueError('Verified update files unavailable; installation unchanged: '+', '.join(missing[:5]))
                error.update_file=missing[0];raise error
            output.writestr(BUNDLE_MANIFEST,data)
            # Bind the baseline and channel to the hashed archive across handoff.
            output.comment=json.dumps(dict(base=result['current_version'],target=result['version'],
                channel=cfg['channel'],repair=repair,manifest=result['manifest_sha256'])).encode()
        kept=('version','current_version','metadata','assets','update_source','manifest_sha256','state')
        return dict({k:result[k] for k in kept},archive=str(archive),download_dir=str(folder),sha256=digest(archive))
    except BaseException:
        shutil.rmtree(folder,ignore_errors=True);raise


def payload_sources(result,cfg):
    """Published ZIPs in order of cost. Hashes, not the source, decide validity."""
    meta,assets=result['metadata'],result['assets']
    def whole(url,sha):
        def read(needed,take):
            with zipfile.ZipFile(io.BytesIO(download_verified(url,sha,'ZIP SHA256 mismatch'))) as z:
                for name in set(z.namelist()).intersection(needed):take(name,z.read(name))
        return read
    def selected(url,manifest=True):
        def read(needed,take):
            with RemoteDelta(url) as remote,zipfile.ZipFile(remote) as z:
                wanted=[i for i in z.infolist() if i.filename in needed]
                if wanted and manifest:
                    # Skip transferring files this payload has in another version.
                    known=json.loads(z.read(BUNDLE_MANIFEST))['files']
                    wanted=[i for i in wanted if known.get(i.filename)==needed[i.filename]]
                if wanted:report_progress('필요한 파일 다운로드 중 · %d개'%len(wanted))
                for info in sorted(wanted,key=lambda i:i.header_offset):
                    download_checkpoint();take(info.filename,z.read(info),keep=True)
        return read
    def release(tag):
        def read(needed,take):selected(INSTALLER_PAYLOAD%tag.lstrip('v'))(needed,take)
        return read
    def history(needed,take):
        """Last resort: the newest intermediate delta holding each missing file."""
        choices=(result['release_choices'] if cfg['channel']=='DEV'
                 else stable_history(cfg,meta,result['release_source']))
        limit=version_key(result['version'])
        for item in sorted(choices,key=lambda r:version_key(r['tag_name']),reverse=True):
            if not needed:return
            if version_key(item['tag_name'])>=limit:continue
            for asset in item['assets']:
                name=asset['name']
                if name.endswith('_Update.zip') or name.endswith('_Auto.zip'):
                    try:selected(asset['browser_download_url'],manifest=name.endswith('_Auto.zip'))(needed,take)
                    except urllib.error.HTTPError as exc:
                        if exc.code!=404:raise
    yield whole(assets[meta['delta']['name']],meta['delta']['sha256'])
    if meta.get('full'):yield selected(assets[meta['full']['name']])
    if cfg['channel']!='DEV':yield release(result['release_source']['tag_name'])
    else:
        yield history
        def stable(needed,take):release(stable_latest(cfg)[-1]['tag_name'])(needed,take)
        yield stable
        return
    yield history


def verify_prepared_update(install,prepared,*,final_check=False):
    """Read-only gate before the handoff; apply() verifies every file again."""
    if update_source(install)!=prepared['update_source']:raise ValueError('Update channel changed')
    if not final_check and digest(prepared['archive'])!=prepared['sha256']:raise ValueError('ZIP SHA256 mismatch')
    if installed_version(install)!=prepared['current_version']:raise ValueError('Installed version changed; check again')
    if version_key(prepared['version'])<=version_key(prepared['current_version']):raise ValueError('Target is not newer')
    return True


def github_update(install, check=False):
    result=inspect_release(install)
    if result['state']=='current':return 'Already current: '+result['version']
    if result['state']!='available':raise ValueError('Project update blocked: '+result['state'])
    if check:return 'Update available: '+result['metadata']['tag']
    prepared=prepare_update(install,result)
    try:return apply(install,prepared['archive'],prepared['sha256'])
    finally:shutil.rmtree(prepared['download_dir'],ignore_errors=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--install', required=True)
    p.add_argument('--zip')
    p.add_argument('--sha256')
    p.add_argument('--recover', action='store_true')
    p.add_argument('--repair', action='store_true')
    p.add_argument('--finish', action='store_true')
    p.add_argument('--github', action='store_true')
    p.add_argument('--check', action='store_true')
    a = p.parse_args()
    if a.check and not a.github: p.error('--check requires --github')
    modes = [a.recover, a.repair, a.finish, a.github, bool(a.zip and a.sha256)]
    if sum(map(bool, modes)) != 1: p.error('Choose exactly one of --github, --repair, --zip/--sha256, --recover, --finish')
    set_progress_callback(lambda message:print(message,flush=True))
    try:
        if a.check: print(github_update(a.install, True)); sys.exit(0)
        with app_closed(a.install, wait=30):
            if a.recover: print(recover(a.install))
            elif a.repair: print(repair(a.install))
            elif a.finish: print(finish(a.install))
            elif a.github: print(github_update(a.install))
            else: print(apply(a.install, a.zip, a.sha256))
    except Exception as exc:
        details=vars(exc).get('update_failure') or failure_details(exc,'repair' if a.repair else 'apply')
        print(describe_failure(details));print(json.dumps(details,ensure_ascii=False))
        sys.exit(1)
