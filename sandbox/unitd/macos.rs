//! The daemon runs as root on macOS, outside of cargo's Seatbelt sandbox, as one
//! can't be started in another, see macos-sandbox/build.sh.
//!
//! There is no gVisor or overlay here. A unit is a normal process, and fails if
//! it writes anywhere but to its own directory or its temporary one.
use std::{
    env, fs, io,
    os::{
        fd::OwnedFd,
        unix::{fs::chown, process::CommandExt},
    },
    path::PathBuf,
    process::{Command, Stdio},
    sync::Mutex,
};

use rustix::io::{FdFlags, fcntl_setfd};

use crate::{Result, Unit, spawn_and_wait};

/// The user that a unit runs as. It has no account.
///
/// Every unit has its own, so that it can't get at other units, and what it leaves
/// running can be killed. Only one that cargo runs again, with the same `out`, gets
/// the same user again, as it has to be able to overwrite its files.
fn uid(out: Option<&str>) -> u32 {
    static OUTS: Mutex<Vec<String>> = Mutex::new(Vec::new());

    let mut outs = OUTS.lock().unwrap();
    let known = out.and_then(|out| outs.iter().position(|known| known == out));
    let index = known.unwrap_or_else(|| {
        outs.push(out.unwrap_or_default().to_owned());
        outs.len() - 1
    });
    700_000 + index as u32
}

/// Has dyld ignore all DYLD_* variables for this program: DYLD_INSERT_LIBRARIES
/// would run code in it, and DYLD_PRINT_TO_FILE would overwrite a file.
#[used]
#[unsafe(link_section = "__RESTRICT,__restrict")]
static RESTRICT: u8 = 0;

/// Beside this program, where only root can write.
fn beside(name: &str) -> Result<PathBuf> {
    Ok(env::current_exe()?.with_file_name(name))
}

pub fn socket() -> Result<PathBuf> {
    beside("socket")
}

pub struct Sandbox {
    pub command: Command,
    uid: u32,
    tmp: String,
    /// A build script's directory.
    out: Option<String>,
}

impl Sandbox {
    pub fn new(unit: &Unit, jobserver: &[&OwnedFd]) -> Result<Self> {
        let out = unit.out_dir();
        let uid = uid(out);
        let tmp = beside(&format!("tmp/{uid}"))?.display().to_string();
        fs::create_dir_all(&tmp)?;
        chown(&tmp, Some(uid), None)?;
        for fd in jobserver {
            // Units that start at the same time inherit it too, which is fine,
            // as they all share the one jobserver.
            fcntl_setfd(fd, FdFlags::empty())?;
        }

        let mut command = sandbox_exec(uid, &tmp, out.unwrap_or(&tmp));
        command
            // The unit's environment is not sandbox-exec's own: a build script
            // can set any variable, such as DYLD_INSERT_LIBRARIES, for its
            // crate's rustc.
            .args(["/usr/bin/env", "-i"])
            .args(
                unit.env
                    .iter()
                    .map(|(name, value)| format!("{name}={value}")),
            )
            .args([format!("HOME={tmp}"), format!("TMPDIR={tmp}")])
            .args(&unit.args)
            .current_dir(&unit.cwd);
        let is_rustc = unit.arg("--out-dir").is_some();
        Ok(Self {
            command,
            uid,
            tmp,
            out: out.filter(|_| !is_rustc).map(str::to_owned),
        })
    }

    pub fn finish(self) -> Result<()> {
        if let Some(out) = &self.out {
            // Other users read this, such as the rustc of the build script's
            // crate, but files from mkstemp are only for their owner.
            spawn_and_wait(
                sandbox_exec(self.uid, &self.tmp, out)
                    .args(["/bin/chmod", "-R", "go+rX", out])
                    .stderr(Stdio::null()),
            )?;
        }
        // One that keeps forking can escape this, and still write to `tmp`. It stays
        // in its sandbox, though, and can't replace what cargo runs, see
        // `wrap_build_script`.
        spawn_and_wait(Command::new("/usr/bin/pkill").args([
            "-KILL",
            "-U",
            &self.uid.to_string(),
        ]))?;
        let _ = fs::remove_dir_all(self.tmp);
        Ok(())
    }
}

/// Makes this process run as the user `id`, in the group `id` only.
///
/// `Command::uid` would leave it in the group of root, wheel: it calls
/// setgroups(0), which on macOS makes that the effective group. perl then takes
/// itself for a setgid program, and OpenSSL's Configure fails.
fn become_user(id: u32) -> io::Result<()> {
    // SAFETY: `id` outlives the call that takes a pointer to it.
    let is_done =
        unsafe { libc::setgid(id) == 0 && libc::setgroups(1, &id) == 0 && libc::setuid(id) == 0 };
    if is_done {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

/// The arguments of `unitd --serve` are the sandbox-exec command to use.
fn sandbox_exec(uid: u32, tmp: &str, out: &str) -> Command {
    let mut command = Command::new("/usr/bin/sandbox-exec");
    command
        .args(env::args().skip(2))
        .arg(format!("-DTMP={tmp}"))
        .arg(format!("-DOUT={out}"))
        .env_clear();
    // SAFETY: `become_user` only makes system calls.
    unsafe { command.pre_exec(move || become_user(uid)) };
    command
}
