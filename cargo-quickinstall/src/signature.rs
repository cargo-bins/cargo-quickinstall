use std::fmt::Display;

use minisign_verify::{PublicKey, Signature, StreamVerifier};

use crate::InstallError;

/// The key in `minisign.pub`, which signs every tarball.
pub(crate) const PUBLIC_KEY: &str = "RWTdnnab2pAka9OdwgCMYyOE66M/BlQoFWaJ/JjwcPV+f3n24IRTj97t";

/// Checks that `signature` is for the data that `download` gives the
/// verifier, and for the name `file_name`.
///
/// Without the name, the signed tarball of another crate, version or target
/// could be passed off as this one.
pub(crate) fn verify_signature(
    public_key: &str,
    file_name: &str,
    signature: &str,
    download: impl FnOnce(&mut StreamVerifier<'_>) -> Result<(), InstallError>,
) -> Result<(), InstallError> {
    let invalid = |reason: &dyn Display| InstallError::InvalidSignature {
        file_name: file_name.to_string(),
        reason: reason.to_string(),
    };

    let public_key = PublicKey::from_base64(public_key).map_err(|err| invalid(&err))?;
    let signature = Signature::decode(signature).map_err(|err| invalid(&err))?;
    let mut verifier = public_key
        .verify_stream(&signature)
        .map_err(|err| invalid(&err))?;

    // "timestamp:1798546114\tfile:foo-1.0.0-x86_64-apple-darwin.tar.gz\thashed".
    // `finalize` checks that this comment is signed too.
    if !signature
        .trusted_comment()
        .split('\t')
        .any(|field| field.strip_prefix("file:") == Some(file_name))
    {
        return Err(invalid(&"it is for a different file"));
    }

    download(&mut verifier)?;
    verifier.finalize().map_err(|err| invalid(&err))
}

#[cfg(test)]
mod tests {
    use super::*;

    // The example of minisign-verify's documentation, a file `test` that contains "test".
    const KEY: &str = "RWQf6LRCGA9i53mlYecO4IzT51TGPpvWucNSCh1CBM0QTaLn73Y7GFO3";
    const SIGNATURE: &str = "untrusted comment: signature from minisign secret key
RUQf6LRCGA9i559r3g7V1qNyJDApGip8MfqcadIgT9CuhV3EMhHoN1mGTkUidF/z7SrlQgXdy8ofjb7bNJJylDOocrCo8KLzZwo=
trusted comment: timestamp:1633700835\tfile:test\tprehashed
wLMDjy9FLAuxZ3q4NlEvkgtyhrr0gtTu6KC4KBJdITbbOeAi1zBIYo0v4iTgt8jJpIidRJnp94ABQkJAgAooBQ==";

    fn is_valid(public_key: &str, file_name: &str, tarball: &[u8], signature: &str) -> bool {
        let res = verify_signature(public_key, file_name, signature, |verifier| {
            verifier.update(tarball);
            Ok(())
        });
        match res {
            Ok(()) => true,
            Err(InstallError::InvalidSignature { .. }) => false,
            Err(err) => panic!("{}", err),
        }
    }

    #[test]
    fn test_verify_signature() {
        assert!(is_valid(KEY, "test", b"test", SIGNATURE));

        assert!(!is_valid(PUBLIC_KEY, "test", b"test", SIGNATURE));
        assert!(!is_valid(KEY, "test2", b"test", SIGNATURE));
        assert!(!is_valid(KEY, "test", b"tampered", SIGNATURE));
        let renamed = SIGNATURE.replace("file:test", "file:test2");
        assert!(!is_valid(KEY, "test2", b"test", &renamed));
        assert!(!is_valid(KEY, "test", b"test", ""));
    }

    #[test]
    fn test_public_key() {
        let minisign_pub = include_str!("../../minisign.pub");
        assert_eq!(minisign_pub.lines().last(), Some(PUBLIC_KEY));
    }
}
