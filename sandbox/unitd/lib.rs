//! Runs every unit of a cargo build, a rustc or a build script, in a sandbox of
//! its own, so that a crate's code can only write its own unit's output.
//!
//! cargo runs in a strict sandbox, which can't create others. This program asks
//! for them there, over a unix socket, and creates them as a daemon outside of
//! it, which can, see linux.rs and macos.rs:
//!
//! - `unitd --serve` is the daemon.
//! - `unitd <rustc> <arguments>` is what cargo runs, as its RUSTC_WRAPPER.
//! - `#!<unitd> --build-script=<path>` is what it then puts in the place of
//!   every build script, as cargo has no stable wrapper for running those.
//!
//! So crate code only ever runs in the sandboxes, and those don't have the
//! socket. A build script can set any variable for its crate's rustc, though,
//! and cargo runs `unitd` with those too. So that they can't run anything there,
//! this program is linked statically, for LD_PRELOAD, and RUSTC_WRAPPER is an
//! absolute path, for PATH. macOS has no static programs, see `RESTRICT` in
//! macos.rs for that.
//!
//! The sandboxes rely on cargo giving every unit a directory of its own to write
//! to, which it does since 1.101.
use std::{
    convert::Infallible,
    env,
    error::Error,
    fs::{self, File},
    io::{self, BufRead, BufReader, IoSlice, IoSliceMut, Write},
    mem::MaybeUninit,
    os::{
        fd::{AsFd, AsRawFd, BorrowedFd, OwnedFd},
        unix::{
            fs::{FileTypeExt, PermissionsExt},
            net::{UnixListener, UnixStream},
            process::ExitStatusExt,
        },
    },
    path::Path,
    process::{Command, ExitStatus},
    sync::Mutex,
    thread,
};

use rustix::{
    event::{PollFd, PollFlags, poll},
    io::{FdFlags, fcntl_setfd},
    net::{
        RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags, SendAncillaryBuffer,
        SendAncillaryMessage, SendFlags, recvmsg, sendmsg,
    },
};
use serde::{Deserialize, Serialize};

type Result<T, E = Box<dyn Error + Send + Sync>> = std::result::Result<T, E>;

#[cfg_attr(target_os = "macos", path = "macos.rs")]
#[cfg_attr(not(target_os = "macos"), path = "linux.rs")]
mod platform;
use platform::Sandbox;

/// What a unit can come with: stdin, stdout, stderr and the two ends of cargo's
/// jobserver.
const MAX_FDS: usize = 5;

/// What cargo wants to run. File descriptors come with it, first its stdin,
/// stdout and stderr.
#[derive(Serialize, Deserialize)]
struct Unit {
    args: Vec<String>,
    env: Vec<(String, String)>,
    cwd: String,
    /// Which of the file descriptors are for reading from cargo's jobserver and
    /// for writing to it.
    jobserver: Option<[usize; 2]>,
}

/// Returns the exit code.
pub fn main() -> i32 {
    let args: Vec<String> = env::args().skip(1).collect();
    let result = match args.first().map(String::as_str) {
        Some("--serve") => serve().map(|never| match never {}),
        Some(arg) if let Some(path) = arg.strip_prefix("--build-script=") => {
            forward(vec![path.into()])
        }
        _ => forward(args),
    };
    result.unwrap_or_else(|err| {
        eprintln!("unitd: {err}");
        1
    })
}

/// Has the daemon run `args`, and returns its exit code.
fn forward(args: Vec<String>) -> Result<i32> {
    let mut unit = Unit {
        args,
        env: env::vars().collect(),
        cwd: env::current_dir()?.display().to_string(),
        jobserver: None,
    };

    let fifo;
    let auth = unit.jobserver_auth().unwrap_or_default();
    let jobserver = if let Some(path) = auth.strip_prefix("fifo:") {
        // The unit can't open it from outside its sandbox, but it can use one
        // that is open already, just like a pipe.
        fifo = File::options().read(true).write(true).open(path)?;
        if !fifo.metadata()?.file_type().is_fifo() {
            return Err(format!("{path} is not a fifo").into());
        }
        Some([fifo.as_fd(), fifo.as_fd()])
    } else if let Some((read, write)) = auth.split_once(',') {
        let pipe = [read.parse()?, write.parse()?];
        // SAFETY: cargo passes these to every unit, and nothing here closes them.
        Some(pipe.map(|fd| unsafe { BorrowedFd::borrow_raw(fd) }))
    } else {
        None
    };

    let (stdin, stdout, stderr) = (io::stdin(), io::stdout(), io::stderr());
    let mut fds = vec![stdin.as_fd(), stdout.as_fd(), stderr.as_fd()];
    if let Some(ends) = jobserver {
        unit.jobserver = Some([fds.len(), fds.len() + 1]);
        fds.extend(ends);
    }

    if cfg!(target_os = "macos")
        && let Some(out) = unit.out_dir()
    {
        // The unit is another user there, see macos.rs.
        fs::set_permissions(out, fs::Permissions::from_mode(0o777))?;
    }

    let mut socket = UnixStream::connect(platform::socket()?)?;
    let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(MAX_FDS))];
    let mut ancillary = SendAncillaryBuffer::new(&mut space);
    assert!(ancillary.push(SendAncillaryMessage::ScmRights(&fds)));
    sendmsg(
        &socket,
        &[IoSlice::new(b"\n")],
        &mut ancillary,
        SendFlags::empty(),
    )?;
    socket.write_all(&serde_json::to_vec(&unit)?)?;
    socket.write_all(b"\n")?;

    let code: Result<i32, String> = serde_json::from_reader(socket)?;
    let code = code?;
    // Of what cargo links, only build scripts don't get a CARGO_BIN_NAME.
    if code == 0
        && unit.arg("--crate-type") == Some("bin")
        && unit.env("CARGO_BIN_NAME").is_none()
        && let (Some(out), Some(name)) = (unit.arg("--out-dir"), unit.arg("--crate-name"))
    {
        wrap_build_script(out, name)?;
    }
    Ok(code)
}

fn serve() -> Result<Infallible> {
    let path = platform::socket()?;
    let listener = UnixListener::bind(&path)?;
    // The daemon and cargo are different users on macOS.
    fs::set_permissions(path, fs::Permissions::from_mode(0o666))?;
    loop {
        poll(&mut [PollFd::new(&listener, PollFlags::IN)], None)?;
        let socket = {
            let _forking = FORKING.lock().unwrap();
            listener.accept()?.0
        };
        thread::spawn(move || {
            let code = run(&socket).map_err(|err| err.to_string());
            serde_json::to_writer(socket, &code)
        });
    }
}

/// Reads a unit from `socket` and runs it in a sandbox.
fn run(socket: &UnixStream) -> Result<i32> {
    let fds = receive_fds(socket)?;
    let mut unit = String::new();
    BufReader::new(socket).read_line(&mut unit)?;
    let mut unit: Unit = serde_json::from_str(&unit)?;

    // What a unit runs itself is in its sandbox already, and that has a /tmp of
    // its own.
    unit.env
        .retain(|(name, _)| name != "RUSTC_WRAPPER" && name != "TMPDIR");

    let fd = |index: usize| fds.get(index).ok_or("a file descriptor is missing");
    let mut jobserver = Vec::new();
    if let Some([read, write]) = unit.jobserver {
        jobserver = vec![fd(read)?, fd(write)?];
        unit.set_jobserver(jobserver[0], jobserver[1]);
    }

    let mut sandbox = Sandbox::new(&unit, &jobserver)?;
    sandbox
        .command
        .stdin(fd(0)?.try_clone()?)
        .stdout(fd(1)?.try_clone()?)
        .stderr(fd(2)?.try_clone()?);
    let status = spawn_and_wait(&mut sandbox.command);
    sandbox.finish()?;
    let status = status?;

    Ok(status
        .code()
        .unwrap_or_else(|| 128 + status.signal().unwrap_or(0)))
}

/// Held while a process starts, and while the daemon gets file descriptors, which
/// that must not inherit: on macOS they don't come with close-on-exec set.
static FORKING: Mutex<()> = Mutex::new(());

fn spawn_and_wait(command: &mut Command) -> io::Result<ExitStatus> {
    let child = {
        let _forking = FORKING.lock().unwrap();
        command.spawn()
    };
    child?.wait()
}

fn receive_fds(socket: &UnixStream) -> Result<Vec<OwnedFd>> {
    let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(MAX_FDS))];
    let mut ancillary = RecvAncillaryBuffer::new(&mut space);
    let mut byte = [0];
    let _forking = FORKING.lock().unwrap();
    recvmsg(
        socket,
        &mut [IoSliceMut::new(&mut byte)],
        &mut ancillary,
        RecvFlags::empty(),
    )?;
    let fds: Vec<_> = ancillary
        .drain()
        .filter_map(|message| match message {
            RecvAncillaryMessage::ScmRights(fds) => Some(fds),
            _ => None,
        })
        .flatten()
        .collect();
    for fd in &fds {
        fcntl_setfd(fd, FdFlags::CLOEXEC)?;
    }
    Ok(fds)
}

/// Puts a script that has the daemon run it in the place of a build script that
/// rustc has just linked.
fn wrap_build_script(out: &str, name: &str) -> Result<()> {
    // cargo runs what is here outside of the sandboxes, so it must not be
    // anything else that the unit put here, such as a symlink. A process that is
    // left of the unit could still do that, so `out` becomes a new directory,
    // which only cargo can write to.
    let unit_out = format!("{out}.unit");
    fs::rename(out, &unit_out)?;
    fs::create_dir(out)?;
    for file in fs::read_dir(&unit_out)? {
        let file = file?;
        if file.file_type()?.is_file() {
            fs::rename(file.path(), Path::new(out).join(file.file_name()))?;
        }
    }
    let _ = fs::remove_dir_all(unit_out);

    let path = &format!("{out}/{name}");
    if !fs::symlink_metadata(path)?.is_file() {
        return Err(format!("{path} is not a file").into());
    }
    let real = format!("{path}.real");
    fs::rename(path, &real)?;
    fs::write(
        path,
        format!(
            "#!{} --build-script={real}\n",
            env::current_exe()?.display()
        ),
    )?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o755))?;
    Ok(())
}

impl Unit {
    /// The value of the option `name`.
    fn arg(&self, name: &str) -> Option<&str> {
        let position = self.args.iter().position(|arg| arg == name)?;
        self.args.get(position + 1).map(String::as_str)
    }

    fn env(&self, name: &str) -> Option<&str> {
        let (_, value) = self.env.iter().find(|(n, _)| n == name)?;
        Some(value)
    }

    /// How to reach cargo's jobserver: `8,9`, the file descriptors of a pipe, or
    /// `fifo:<path>`. Cargo uses a pipe so far.
    fn jobserver_auth(&self) -> Option<&str> {
        self.env("CARGO_MAKEFLAGS")?
            .split_whitespace()
            .find_map(|flag| flag.strip_prefix("--jobserver-auth="))
    }

    /// Tells the unit to reach the jobserver by the daemon's file descriptors,
    /// which it inherits.
    fn set_jobserver(&mut self, read: &OwnedFd, write: &OwnedFd) {
        let Some(auth) = self.jobserver_auth() else {
            return;
        };
        let old = format!("={auth}");
        let new = format!("={},{}", read.as_raw_fd(), write.as_raw_fd());
        for (name, value) in &mut self.env {
            if ["CARGO_MAKEFLAGS", "MAKEFLAGS", "MFLAGS"].contains(&name.as_str()) {
                *value = value.replace(&old, &new);
            }
        }
    }

    /// The only directory that the unit may write to: rustc's `--out-dir`, or a
    /// build script's `OUT_DIR`. `rustc -vV` and the like have none.
    fn out_dir(&self) -> Option<&str> {
        self.arg("--out-dir").or_else(|| self.env("OUT_DIR"))
    }
}
