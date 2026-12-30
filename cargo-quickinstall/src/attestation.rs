use std::{
    io::ErrorKind,
    path::Path,
    process::{Command, Stdio},
};

use crate::InstallError;

/// Requires that a workflow of quickinstall's repository attested `tarball`,
/// if the GitHub CLI is there to check that.
pub(crate) fn verify_attestation(file_name: &str, tarball: &Path) -> Result<(), InstallError> {
    let refuse = |reason| {
        Err(InstallError::InvalidSignature {
            file_name: file_name.to_string(),
            reason,
        })
    };

    let gh = Command::new("gh")
        .args(["attestation", "verify"])
        .arg(tarball)
        .args(["--repo", "cargo-bins/cargo-quickinstall"])
        .args(["--hostname", "github.com"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn();
    let gh = match gh {
        Ok(gh) => gh,
        Err(err) if err.kind() == ErrorKind::NotFound => return Ok(()),
        #[cfg(unix)]
        Err(_) if !gh_in_path() => return Ok(()),
        Err(err) => return refuse(format!("can't run gh to check its attestation: {err}")),
    };
    // It takes a few seconds, and gh has no timeout.
    println!("Checking the GitHub attestation of {file_name}");
    let output = gh.wait_with_output()?;
    let stderr = String::from_utf8_lossy(&output.stderr);

    if output.status.success() {
        println!("Verified the GitHub attestation of {file_name}");
        Ok(())
    // gh's exit code if it isn't logged in.
    } else if output.status.code() == Some(4) {
        println!("Skipped it, as gh isn't logged in");
        Ok(())
    } else if stderr.starts_with("unknown command") || stderr.starts_with("unknown flag") {
        println!("Skipped it, as gh is too old");
        Ok(())
    } else {
        refuse(format!(
            "gh can't verify its GitHub attestation: {}",
            stderr.trim()
        ))
    }
}

/// Whether PATH has an executable gh. Without one, running it can fail with
/// another error than `NotFound`, e.g. if a PATH entry can't be read.
#[cfg(unix)]
fn gh_in_path() -> bool {
    use std::os::unix::fs::PermissionsExt;

    let is_executable = |dir: std::path::PathBuf| {
        dir.join("gh")
            .metadata()
            .is_ok_and(|gh| gh.is_file() && gh.permissions().mode() & 0o111 != 0)
    };
    std::env::var_os("PATH").is_some_and(|path| std::env::split_paths(&path).any(is_executable))
}
