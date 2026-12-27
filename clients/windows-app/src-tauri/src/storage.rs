//! Windows-only private storage shared with freefall.server.windows_storage.
//! Both runtimes lock <stem>.lock from the first read through the replacement.
use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::os::windows::ffi::OsStrExt;
use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
use std::os::windows::io::{AsRawHandle, FromRawHandle};
use std::path::Path;
use std::time::{Duration, Instant};

use windows::Win32::Foundation::{CloseHandle, HANDLE, HLOCAL, LocalFree};
use windows::Win32::Security::Authorization::*;
use windows::Win32::Security::*;
use windows::Win32::Storage::FileSystem::*;
use windows::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};
use windows::core::{HSTRING, PWSTR};

struct LocalAllocation(*mut std::ffi::c_void);
impl Drop for LocalAllocation {
    fn drop(&mut self) {
        // SAFETY: each instance owns one LocalAlloc result from the security APIs.
        unsafe {
            LocalFree(Some(HLOCAL(self.0)));
        }
    }
}

fn denied() -> io::Error {
    io::ErrorKind::PermissionDenied.into()
}

fn exists(path: &Path, directory: bool) -> io::Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(m)
            if m.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT.0 == 0
                && if directory { m.is_dir() } else { m.is_file() } =>
        {
            Ok(true)
        }
        Ok(_) => Err(denied()),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e),
    }
}

struct Private(LocalAllocation);

impl Private {
    fn attributes(&self) -> SECURITY_ATTRIBUTES {
        SECURITY_ATTRIBUTES {
            nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: self.0.0,
            bInheritHandle: false.into(),
        }
    }

    fn prepare(dir: &Path) -> io::Result<Self> {
        if !exists(dir.parent().ok_or_else(denied)?, true)? {
            return Err(denied());
        }
        // SAFETY: TOKEN_USER and its SID live in aligned storage for this entire
        // scope. Owner and DACL pointers borrow the returned security descriptor.
        unsafe {
            let mut token = HANDLE::default();
            OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token)?;
            let mut bytes = 0;
            let _ = GetTokenInformation(token, TokenUser, None, 0, &mut bytes);
            let mut buffer = vec![0usize; (bytes as usize).div_ceil(size_of::<usize>())];
            let result = GetTokenInformation(token, TokenUser, Some(buffer.as_mut_ptr().cast()), bytes, &mut bytes);
            let _ = CloseHandle(token);
            result?;
            let user = (*buffer.as_ptr().cast::<TOKEN_USER>()).User.Sid;
            let mut sid = PWSTR::null();
            ConvertSidToStringSidW(user, &mut sid)?;
            let _sid_text = LocalAllocation(sid.0.cast());
            let sid = sid.to_string().map_err(|_| denied())?;
            let sddl = HSTRING::from(format!("O:{sid}D:P(A;OICI;FA;;;{sid})"));
            let mut private = PSECURITY_DESCRIPTOR::default();
            ConvertStringSecurityDescriptorToSecurityDescriptorW(&sddl, SDDL_REVISION_1, &mut private, None)?;
            let security = Self(LocalAllocation(private.0));
            let name = HSTRING::from(dir.as_os_str());
            if !exists(dir, true)? {
                if let Err(e) = CreateDirectoryW(&name, Some(&security.attributes())) {
                    if !exists(dir, true)? {
                        return Err(e.into());
                    }
                }
            }
            let mut owner = PSID::default();
            let mut acl = std::ptr::null_mut();
            let mut sd = PSECURITY_DESCRIPTOR::default();
            GetNamedSecurityInfoW(
                &name,
                SE_FILE_OBJECT,
                OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
                Some(&mut owner),
                None,
                Some(&mut acl),
                None,
                &mut sd,
            )
            .ok()?;
            let _descriptor = LocalAllocation(sd.0);
            if owner.0.is_null() || acl.is_null() || EqualSid(user, owner).is_err() {
                return Err(denied());
            }
            for i in 0..(*acl).AceCount {
                let mut ptr = std::ptr::null_mut();
                GetAce(acl, i.into(), &mut ptr)?;
                let header = &*ptr.cast::<ACE_HEADER>();
                if header.AceFlags & INHERIT_ONLY_ACE.0 as u8 != 0 || header.AceType == 1 {
                    continue;
                }
                // Fail closed for unfamiliar ACE layouts. Only the owner, Local
                // System and Administrators may modify this directory or its ACL.
                if header.AceType != 0 || usize::from(header.AceSize) < size_of::<ACCESS_ALLOWED_ACE>() {
                    return Err(denied());
                }
                let ace = ptr.cast::<ACCESS_ALLOWED_ACE>();
                let principal = PSID(std::ptr::addr_of_mut!((*ace).SidStart).cast());
                if (*ace).Mask & 0x500D0156 != 0
                    && EqualSid(user, principal).is_err()
                    && !IsWellKnownSid(principal, WinLocalSystemSid).as_bool()
                    && !IsWellKnownSid(principal, WinBuiltinAdministratorsSid).as_bool()
                {
                    return Err(denied());
                }
            }
            Ok(security)
        }
    }

    fn create(&self, path: &Path, lock: bool) -> io::Result<File> {
        // SAFETY: CreateFileW returns an owned handle, transferred exactly once to File.
        unsafe {
            let handle = CreateFileW(
                &HSTRING::from(path.as_os_str()),
                0xc0000000,
                if lock {
                    FILE_SHARE_READ | FILE_SHARE_WRITE
                } else {
                    FILE_SHARE_MODE(0)
                },
                Some(&self.attributes()),
                if lock { OPEN_ALWAYS } else { CREATE_NEW },
                FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )?;
            Ok(File::from_raw_handle(handle.0))
        }
    }
}

pub(super) fn lock(path: &Path) -> io::Result<(File, Option<Vec<u8>>)> {
    let dir = path.parent().ok_or_else(denied)?;
    let security = Private::prepare(dir)?;
    let lock = path.with_extension("lock");
    exists(&lock, false)?;
    let file = security.create(&lock, true)?;
    let start = Instant::now();
    loop {
        match file.try_lock() {
            Ok(()) => break,
            Err(fs::TryLockError::WouldBlock) if start.elapsed() < Duration::from_secs(2) => {
                std::thread::sleep(Duration::from_millis(20))
            }
            Err(e) => return Err(e.into()),
        }
    }
    let present = exists(path, false)?;
    let snapshot = read(path)?;
    if present != snapshot.is_some() {
        return Err(io::ErrorKind::InvalidData.into());
    }
    Ok((file, snapshot))
}

pub(super) fn read(path: &Path) -> io::Result<Option<Vec<u8>>> {
    if !exists(path, false)? {
        return Ok(None);
    }
    let mut f = File::options()
        .read(true)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
        .open(path)?;
    let mut out = Vec::new();
    let mut block = [0; 8192];
    loop {
        let n = f.read(&mut block)?;
        if n == 0 {
            return Ok(Some(out));
        }
        out.try_reserve(n).map_err(|_| io::ErrorKind::OutOfMemory)?;
        out.extend_from_slice(&block[..n]);
    }
}

pub(super) fn replace(path: &Path, data: &[u8], expected: Option<&[u8]>) -> io::Result<()> {
    let dir = path.parent().ok_or_else(denied)?;
    let security = Private::prepare(dir)?;
    let tmp = dir.join(format!(".storage-{:?}.tmp", windows::core::GUID::new()?));
    let mut file = security.create(&tmp, false)?;
    let written = file.write_all(data).and_then(|_| file.sync_all());
    drop(file);
    let result = written.and_then(|_| {
        let Some(expected) = expected else {
            // Publish a new file atomically without replacing a racing creator.
            return fs::hard_link(&tmp, path);
        };
        // Deny in-place writes while checking and publishing. Delete sharing
        // is required for same-directory rename on Windows.
        let _guard = File::options()
            .read(true)
            .share_mode(5)
            .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
            .open(path)?;
        if read(path)?.as_deref() != Some(expected) {
            return Err(io::ErrorKind::InvalidData.into());
        }
        publish(&tmp, path)
    });
    if expected.is_none() || result.is_err() {
        let _ = fs::remove_file(tmp);
    }
    result
}

// FileRenameInfoEx lets us hold the read guard while replacing an existing
// target. Ordinary MoveFileEx would fail with access denied in this case.
fn publish(tmp: &Path, path: &Path) -> io::Result<()> {
    let source = File::options()
        .access_mode(0x10000)
        .share_mode(0)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
        .open(tmp)?;
    let name: Vec<u16> = path.as_os_str().encode_wide().collect();
    let len = size_of_val(name.as_slice());
    let bytes = size_of::<FILE_RENAME_INFO>() + len;
    let mut buf = vec![0usize; bytes.div_ceil(size_of::<usize>())];
    let info = buf.as_mut_ptr().cast::<FILE_RENAME_INFO>();
    // SAFETY: the aligned, zeroed buffer includes the variable-length UTF-16
    // filename. Both it and the owned source handle outlive the Win32 call.
    unsafe {
        (*info).Anonymous.Flags = 3; // REPLACE_IF_EXISTS | POSIX_SEMANTICS
        (*info).FileNameLength = len as u32;
        std::ptr::copy_nonoverlapping(
            name.as_ptr(),
            std::ptr::addr_of_mut!((*info).FileName).cast(),
            name.len(),
        );
        SetFileInformationByHandle(
            HANDLE(source.as_raw_handle()),
            FileRenameInfoEx,
            info.cast(),
            bytes as u32,
        )?;
    }
    Ok(())
}
