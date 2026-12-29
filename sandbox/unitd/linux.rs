//! cargo and the daemon each have a container on Linux, see build-version.sh.
use std::{
    fs,
    os::fd::{AsRawFd, OwnedFd},
    path::PathBuf,
    process::Command,
    sync::atomic::{AtomicU32, Ordering},
};

use rustix::io::{FdFlags, fcntl_setfd};
use serde_json::json;

use crate::{Result, Unit};

const SOCKET_DIR: &str = "/run/unitd";

pub fn socket() -> Result<PathBuf> {
    Ok("/run/unitd/socket".into())
}

pub struct Sandbox {
    pub command: Command,
}

impl Sandbox {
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
    pub fn new(unit: &Unit, jobserver: &[&OwnedFd]) -> Result<Self> {
        static UNITS: AtomicU32 = AtomicU32::new(0);
        const BUNDLE: &str = "/tmp/bundle";

        let mut command = Command::new("bwrap");
        command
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
            command.args(["--bind", out, out]);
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

        command
            .args(["--ro-bind", &bundle, BUNDLE, "--", "/opt/gvisor/runsc"])
            .args(["--rootless", "--ignore-cgroups", "--network=none"])
            .args(["--root=/tmp/runsc", "--overlay2=root:memory", "run"])
            .args(["--bundle", BUNDLE]);
        for fd in jobserver {
            // Units that start at the same time inherit it too, which is fine, as
            // they all share the one jobserver.
            fcntl_setfd(fd, FdFlags::empty())?;
            let fd = fd.as_raw_fd();
            command.arg(format!("--pass-fd={fd}:{fd}"));
        }
        command.arg("unit");
        Ok(Self { command })
    }

    /// The processes of the unit are gone already, with the sandbox.
    pub fn finish(self) -> Result<()> {
        Ok(())
    }
}
