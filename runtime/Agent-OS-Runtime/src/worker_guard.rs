//! Single-threaded, re-executed demo worker only. Install before reading stdin.
//! Linux x86_64 needs close_range and seccomp filtering. Unsupported kernels
//! and platforms (including macOS) refuse multi-user dispatch before any job
//! bytes are handed over. Single-user demos and Host-local answers are unchanged.
//! This is not a general sandbox for arbitrary executables or untrusted loaders.
use std::{io, process::Stdio};
use tokio::process::Command;

pub(crate) fn prepare(command: &mut Command) {
    command
        .env_clear()
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    if let Some(ms) = std::env::var("DEMO_MS")
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
    {
        command.env("DEMO_MS", ms.to_string());
    }
}

#[cfg(all(
    target_os = "linux",
    target_pointer_width = "64",
    target_endian = "little",
    target_arch = "x86_64"
))]
pub(crate) fn restrict() -> io::Result<()> {
    use std::ffi::{c_int, c_long};
    // Linux UAPI: filter.h sock_filter / sock_fprog, seccomp.h seccomp_data.
    #[repr(C)]
    struct Filter(u16, u8, u8, u32);
    #[repr(C)]
    struct Program {
        len: u16,
        filter: *const Filter,
    }
    unsafe extern "C" {
        fn prctl(op: c_int, ...) -> c_int;
        fn syscall(number: c_long, ...) -> c_long;
    }
    // Native syscall numbers from unistd_64.h:
    // read, write, close, mmap, mprotect, munmap, brk, rt_sigreturn, readv,
    // writev, sched_yield, mremap, madvise, nanosleep, exit, sigaltstack,
    // futex, clock_gettime, clock_nanosleep, exit_group, getrandom.
    let (arch, calls) = (
        0xc000003e,
        [
            0, 1, 3, 9, 10, 11, 12, 15, 19, 20, 24, 25, 28, 35, 60, 131, 202, 228, 230, 231, 318,
        ],
    );
    const LOAD_WORD: u16 = 0x20;
    const IF_EQUAL: u16 = 0x15;
    const RETURN: u16 = 0x06;
    const DENY: u32 = 0x0005_0001; // SECCOMP_RET_ERRNO | EPERM
    const ALLOW: u32 = 0x7fff_0000;
    let mut rules = vec![
        Filter(LOAD_WORD, 0, 0, 4), // seccomp_data.arch
        Filter(IF_EQUAL, 1, 0, arch),
        Filter(RETURN, 0, 0, DENY),
        Filter(LOAD_WORD, 0, 0, 0), // seccomp_data.nr
    ];
    for nr in calls {
        rules.push(Filter(IF_EQUAL, 0, 1, nr));
        rules.push(Filter(RETURN, 0, 0, ALLOW));
    }
    rules.push(Filter(RETURN, 0, 0, DENY));
    let program = Program {
        len: rules.len() as u16,
        filter: rules.as_ptr(),
    };
    const CLOSE_RANGE: c_long = 436;
    const PR_SET_NO_NEW_PRIVS: c_int = 38;
    const PR_SET_SECCOMP: c_int = 22;
    const SECCOMP_MODE_FILTER: usize = 2;
    // SAFETY: after exec, no threads, Tokio or application-owned descriptors.
    // The worker needs only its three stdio streams. The kernel copies the
    // immutable BPF program while the backing vector is still in scope.
    unsafe {
        if syscall(CLOSE_RANGE, 3u32, u32::MAX, 0u32) != 0
            || prctl(PR_SET_NO_NEW_PRIVS, 1usize, 0usize, 0usize, 0usize) != 0
            || prctl(
                PR_SET_SECCOMP,
                SECCOMP_MODE_FILTER,
                &program as *const Program,
                0usize,
                0usize,
            ) != 0
        {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(())
}

#[cfg(not(all(
    target_os = "linux",
    target_pointer_width = "64",
    target_endian = "little",
    target_arch = "x86_64"
)))]
pub(crate) fn restrict() -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "multi-user worker isolation unavailable",
    ))
}

#[cfg(all(
    test,
    target_os = "linux",
    target_pointer_width = "64",
    target_endian = "little",
    target_arch = "x86_64"
))]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn guarded_subprocess_denies_private_files_and_strips_environment() {
        const PROBE: &str = "AGENT_OS_TEST_WORKER_PATH";
        if let Some(path) = std::env::var_os(PROBE) {
            assert!(std::env::vars_os().all(|(k, _)| k == PROBE || k == "DEMO_MS"));
            // Positive control: the worker OS user would otherwise have access.
            assert_eq!(fs::read(&path).unwrap(), b"synthetic-other-user");
            restrict().unwrap();
            assert_eq!(
                fs::read(&path).unwrap_err().kind(),
                io::ErrorKind::PermissionDenied
            );
            assert_eq!(
                fs::write(&path, b"denied").unwrap_err().kind(),
                io::ErrorKind::PermissionDenied
            );
            std::process::exit(42); // Distinguish completion from a filtered-out test.
        }
        let dir = std::env::temp_dir().join(format!(
            "aos-guard-{}-{}",
            std::process::id(),
            crate::db::now()
        ));
        fs::create_dir(&dir).unwrap();
        let file = dir.join("bob-private");
        fs::write(&file, b"synthetic-other-user").unwrap();
        let mut command = Command::new(std::env::current_exe().unwrap());
        command
            .env("AGENT_OS_ACCOUNTS", "synthetic-account")
            .env("HOST_TOKEN", "synthetic-token");
        prepare(&mut command);
        let output = command
            .into_std()
            .env(PROBE, &file)
            .args([
                "--exact",
                "worker_guard::tests::guarded_subprocess_denies_private_files_and_strips_environment",
                "--test-threads=1",
                "--nocapture",
            ])
            .output()
            .unwrap();
        let original = fs::read(file).unwrap();
        fs::remove_dir_all(dir).unwrap();
        assert_eq!(
            output.status.code(),
            Some(42),
            "guard subprocess: {:?}",
            output
        );
        assert_eq!(original, b"synthetic-other-user");
    }
}
