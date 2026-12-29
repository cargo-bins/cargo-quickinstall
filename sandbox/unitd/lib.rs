//! Runs every unit of a cargo build, a rustc or a build script, in a sandbox of
//! its own, so that a crate's code can only write its own unit's output.
//!
//! cargo runs in the strict container of build-version.sh, which can't create
//! sandboxes. This program asks for them there, over a unix socket, and creates
//! them as a daemon in a second container, which can:
//!
//! - `unitd --serve` is the daemon.
//! - `unitd <rustc> <arguments>` is what cargo runs, as its RUSTC_WRAPPER.
//! - `#!/usr/local/bin/unitd --build-script=<path>` is what the daemon puts in
//!   the place of every build script, as cargo has no stable wrapper for running
//!   those.
//!
//! So crate code only ever runs in the sandboxes, and those don't have the
//! socket. A build script can set any variable for its crate's rustc, though,
//! and cargo runs `unitd` with those too. So that they can't run anything there,
//! this program is linked statically, for LD_PRELOAD, and RUSTC_WRAPPER is an
//! absolute path, for PATH.
//!
//! The sandboxes rely on cargo giving every unit a directory of its own to write
//! to, which it does since 1.101.
use std::{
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
    process::Command,
    sync::atomic::{AtomicU32, Ordering},
    thread,
};

use rustix::{
    io::{FdFlags, fcntl_setfd},
    net::{
        RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags, SendAncillaryBuffer,
        SendAncillaryMessage, SendFlags, recvmsg, sendmsg,
    },
};
use serde::{Deserialize, Serialize};
use serde_json::json;

type Result<T, E = Box<dyn Error + Send + Sync>> = std::result::Result<T, E>;

const SOCKET_DIR: &str = "/run/unitd";
const SOCKET: &str = "/run/unitd/socket";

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
        Some("--serve") => serve().map(|()| 0),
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

    let mut socket = UnixStream::connect(SOCKET)?;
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
    Ok(code?)
}

fn serve() -> Result<()> {
    for socket in UnixListener::bind(SOCKET)?.incoming() {
        let socket = socket?;
        thread::spawn(move || {
            let code = run(&socket).map_err(|err| err.to_string());
            serde_json::to_writer(socket, &code)
        });
    }
    Ok(())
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

    let status = sandbox(&unit, &jobserver)?
        .stdin(fd(0)?.try_clone()?)
        .stdout(fd(1)?.try_clone()?)
        .stderr(fd(2)?.try_clone()?)
        .status()?;

    // Of what cargo links, only build scripts don't get a CARGO_BIN_NAME.
    if status.success()
        && unit.arg("--crate-type") == Some("bin")
        && unit.env("CARGO_BIN_NAME").is_none()
        && let (Some(out), Some(name)) = (unit.arg("--out-dir"), unit.arg("--crate-name"))
    {
        wrap_build_script(&format!("{out}/{name}"))?;
    }
    Ok(status
        .code()
        .unwrap_or_else(|| 128 + status.signal().unwrap_or(0)))
}

fn receive_fds(socket: &UnixStream) -> Result<Vec<OwnedFd>> {
    let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(MAX_FDS))];
    let mut ancillary = RecvAncillaryBuffer::new(&mut space);
    let mut byte = [0];
    recvmsg(
        socket,
        &mut [IoSliceMut::new(&mut byte)],
        &mut ancillary,
        RecvFlags::CMSG_CLOEXEC,
    )?;
    Ok(ancillary
        .drain()
        .filter_map(|message| match message {
            RecvAncillaryMessage::ScmRights(fds) => Some(fds),
            _ => None,
        })
        .flatten()
        .collect())
}

/// Puts a script that has the daemon run it in the place of a build script that
/// rustc has just linked.
fn wrap_build_script(path: &str) -> Result<()> {
    // cargo runs what is here outside of the sandboxes, so it must not be
    // anything else that the unit put here, such as a symlink.
    if !fs::symlink_metadata(path)?.is_file() {
        return Err(format!("{path} is not a file").into());
    }
    let real = format!("{path}.real");
    fs::rename(path, &real)?;
    fs::write(
        path,
        format!("#!/usr/local/bin/unitd --build-script={real}\n"),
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

/// Runs the unit with gVisor, in a bubblewrap sandbox. gVisor implements Linux
/// itself, so crate code does not reach the kernel. A crate that breaks out of
/// it is still in the bubblewrap sandbox, where only the unit's own directory is
/// writable, and there is no network and no socket.
///
/// gVisor takes about 100 milliseconds to start, and then rustc is as fast as
/// without it. That is why plain rustcs don't have a cheaper sandbox, though
/// only a bug in rustc would let a crate run code in those.
///
/// The unit runs as root there, without any capabilities, as gVisor can't map
/// the user of an unprivileged container to anything else. It can write
/// everywhere, but only what it writes to its own directory is kept.
fn sandbox(unit: &Unit, jobserver: &[&OwnedFd]) -> Result<Command> {
    static UNITS: AtomicU32 = AtomicU32::new(0);
    const BUNDLE: &str = "/tmp/bundle";

    let mut sandbox = Command::new("bwrap");
    sandbox
        .args(["--unshare-all", "--unshare-user", "--die-with-parent"])
        .args(["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"])
        .args(["--tmpfs", "/tmp", "--tmpfs", SOCKET_DIR]);
    let mut mounts = vec![
        json!({ "destination": "/proc", "type": "proc" }),
        json!({ "destination": "/sys", "type": "sysfs", "options": ["ro"] }),
        json!({ "destination": "/dev", "type": "dev" }),
        json!({ "destination": "/tmp", "type": "tmpfs" }),
    ];
    if let Some(out) = unit.out_dir() {
        sandbox.args(["--bind", out, out]);
        mounts.push(json!({ "destination": out, "type": "bind", "source": out }));
    }
    // The environment is only in here, and not runsc's own: a build script can
    // set any variable, such as LD_PRELOAD, for its crate's rustc.
    let env: Vec<_> = unit
        .env
        .iter()
        .map(|(name, value)| format!("{name}={value}"))
        // As root, tar gives files the owner that they have in the archive.
        .chain(["TAR_OPTIONS=--no-same-owner --no-same-permissions".into()])
        .collect();
    let bundle = format!("/tmp/unit-{}", UNITS.fetch_add(1, Ordering::Relaxed));
    fs::create_dir(&bundle)?;
    fs::write(
        format!("{bundle}/config.json"),
        serde_json::to_vec(&json!({
            "ociVersion": "1.0.0",
            "root": { "path": "/" },
            "hostname": "sandbox",
            "process": {
                "user": { "uid": 0, "gid": 0 },
                "args": unit.args,
                "env": env,
                "cwd": unit.cwd,
                "noNewPrivileges": true,
            },
            "mounts": mounts,
        }))?,
    )?;

    sandbox
        .args(["--ro-bind", &bundle, BUNDLE, "--", "/opt/gvisor/runsc"])
        .args(["--rootless", "--ignore-cgroups", "--network=none"])
        .args(["--root=/tmp/runsc", "--overlay2=root:memory", "run"])
        .args(["--bundle", BUNDLE]);
    for fd in jobserver {
        // Units that start at the same time inherit it too, which is fine, as
        // they all share the one jobserver.
        fcntl_setfd(fd, FdFlags::empty())?;
        let fd = fd.as_raw_fd();
        sandbox.arg(format!("--pass-fd={fd}:{fd}"));
    }
    sandbox.arg("unit");
    Ok(sandbox)
}
