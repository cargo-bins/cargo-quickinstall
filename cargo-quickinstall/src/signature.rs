use minisign_verify::{Error, PublicKey, Signature};

use crate::InstallError;

/// The key in `minisign.pub`, which signs every tarball.
pub(crate) const PUBLIC_KEY: &str = "RWTdnnab2pAka9OdwgCMYyOE66M/BlQoFWaJ/JjwcPV+f3n24IRTj97t";

/// Checks that `signature` is for `tarball`, and for the name `file_name`.
///
/// Without the name, the signed tarball of another crate, version or target
/// could be passed off as this one.
pub(crate) fn verify_signature(
    public_key: &str,
    file_name: &str,
    tarball: &[u8],
    signature: &str,
) -> Result<(), InstallError> {
    let is_for_file = || -> Result<bool, Error> {
        let signature = Signature::decode(signature)?;
        PublicKey::from_base64(public_key)?.verify(tarball, &signature, false)?;

        // "timestamp:1798546114\tfile:foo-1.0.0-x86_64-apple-darwin.tar.gz\thashed"
        Ok(signature
            .trusted_comment()
            .split('\t')
            .any(|field| field.strip_prefix("file:") == Some(file_name)))
    };

    let reason = match is_for_file() {
        Ok(true) => return Ok(()),
        Ok(false) => "it is for a different file".to_string(),
        Err(err) => err.to_string(),
    };
    Err(InstallError::InvalidSignature {
        file_name: file_name.to_string(),
        reason,
    })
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
        match verify_signature(public_key, file_name, tarball, signature) {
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
