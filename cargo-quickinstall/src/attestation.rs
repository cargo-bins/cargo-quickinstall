use std::{fs, path::Path, process::Stdio};
use tempfile::tempdir;

use crate::{CommandExt, InstallError};

/// Checks that a workflow of quickinstall's repository attested `tarball`,
/// if the GitHub CLI is there and gets an attestation.
///
/// Packages built before 2026-12-29 have none, so it is not required.
pub(crate) fn verify_attestation(file_name: &str, tarball: &Path) -> Result<(), InstallError> {
    let dir = tempdir()?;
    let gh_attestation = |subcommand| {
        let mut cmd = std::process::Command::new("gh");
        cmd.args(["attestation", subcommand, "--hostname", "github.com"])
            .current_dir(dir.path())
            .stdin(Stdio::null());
        cmd
    };
    let repo = ["--repo", "cargo-bins/cargo-quickinstall"];

    // `verify` alone fails in the same way for an invalid attestation as if
    // there is none, or gh isn't logged in or can't reach a server. So what it
    // needs from the network is downloaded first, and may be missing.
    let download = gh_attestation("download")
        .arg(tarball)
        .args(repo)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
    match download {
        Ok(mut download) => {
            println!("Looking for a GitHub attestation of {file_name}");
            download.wait()?;
        }
        Err(_) => return Ok(()),
    }
    // Some versions of gh leave other files here too.
    let bundle = fs::read_dir(dir.path())?
        .flatten()
        .map(|entry| entry.path())
        .find(|path| path.extension() == Some("jsonl".as_ref()));
    let bundle = match bundle {
        Some(bundle) => bundle,
        None => return Ok(()),
    };

    let trusted_root = match gh_attestation("trusted-root").output_checked_status() {
        Ok(output) => output.stdout,
        Err(err) => {
            println!("Can't check the GitHub attestation: {err}");
            return Ok(());
        }
    };
    let trusted_root_path = dir.path().join("trusted_root");
    fs::write(&trusted_root_path, trusted_root)?;

    gh_attestation("verify")
        .arg(tarball)
        .args(repo)
        .arg("--bundle")
        .arg(bundle)
        .arg("--custom-trusted-root")
        .arg(trusted_root_path)
        .output_checked_status()
        .map_err(|err| InstallError::InvalidSignature {
            file_name: file_name.to_string(),
            reason: format!("its GitHub attestation is invalid\n{err}"),
        })?;
    println!("Verified the GitHub attestation of {file_name}");
    Ok(())
}
