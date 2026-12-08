//! Authentication: the SCRAM and password exchanges with the server.

use postgres_protocol::authentication::md5_hash;
use postgres_protocol::authentication::sasl::{ChannelBinding, ScramSha256};

use crate::error::{WireError, wire_error};

/// The only SASL mechanism supported.
pub const MECHANISM: &str = "SCRAM-SHA-256";

/// The password string for an AuthenticationMD5Password request.
#[must_use]
pub fn md5_password(user: &str, password: &str, salt: [u8; 4]) -> String {
    md5_hash(user.as_bytes(), password.as_bytes(), salt)
}

/// Picks the mechanism from the NUL-separated list in AuthenticationSASL.
///
/// # Errors
/// Fails if `SCRAM-SHA-256` is not offered.
pub fn pick_mechanism(server_list: &[u8]) -> Result<&'static str, WireError> {
    if server_list
        .split(|&b| b == 0)
        .any(|m| m == MECHANISM.as_bytes())
    {
        Ok(MECHANISM)
    } else {
        Err(wire_error("server offers no supported SASL mechanism"))
    }
}

/// A SCRAM-SHA-256 client exchange (no channel binding).
pub struct Scram {
    inner: ScramSha256,
    first: Vec<u8>,
}

impl Scram {
    /// Starts an exchange with the given password.
    #[must_use]
    pub fn new(password: &str) -> Self {
        let inner = ScramSha256::new(password.as_bytes(), ChannelBinding::unsupported());
        let first = inner.message().to_vec();
        Self { inner, first }
    }

    /// The client-first message (data of the SASLInitialResponse).
    #[must_use]
    pub fn client_first(&self) -> Vec<u8> {
        self.first.clone()
    }

    /// Consumes the server-first message and returns the client-final message.
    ///
    /// # Errors
    /// Fails if the server message is malformed or the state is wrong.
    pub fn client_final(&mut self, server_first: &[u8]) -> Result<Vec<u8>, WireError> {
        self.inner
            .update(server_first)
            .map_err(|e| wire_error(format!("SCRAM failed: {e}")))?;
        Ok(self.inner.message().to_vec())
    }

    /// Checks the server-final message, including the server signature.
    ///
    /// # Errors
    /// Fails if the signature is wrong or the message is an error.
    pub fn verify(&mut self, server_final: &[u8]) -> Result<(), WireError> {
        self.inner
            .finish(server_final)
            .map_err(|e| wire_error(format!("SCRAM server verification failed: {e}")))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use base64::Engine as _;
    use base64::engine::general_purpose::STANDARD;
    use hmac::{Hmac, KeyInit, Mac};
    use sha2::{Digest, Sha256};

    fn hmac(key: &[u8], data: &[u8]) -> Vec<u8> {
        let mut m = <Hmac<Sha256> as KeyInit>::new_from_slice(key).unwrap();
        m.update(data);
        m.finalize().into_bytes().to_vec()
    }

    fn pbkdf2(password: &[u8], salt: &[u8], iters: u32) -> Vec<u8> {
        let mut first = salt.to_vec();
        first.extend([0, 0, 0, 1]);
        let mut u = hmac(password, &first);
        let mut out = u.clone();
        for _ in 1..iters {
            u = hmac(password, &u);
            out.iter_mut().zip(&u).for_each(|(o, x)| *o ^= x);
        }
        out
    }

    /// Runs the exchange against a simulated server; returns the verify result.
    fn exchange(forge: bool) -> Result<(), WireError> {
        let mut c = Scram::new("pencil");
        let first = String::from_utf8(c.client_first()).unwrap();
        let bare = first.strip_prefix("n,,").unwrap();
        let nonce = bare.split_once(",r=").unwrap().1;
        let salt = b"saltsalt";
        let server_first = format!("r={nonce}srv,s={},i=4096", STANDARD.encode(salt));
        let fin = String::from_utf8(c.client_final(server_first.as_bytes())?).unwrap();
        let without_proof = fin.rsplit_once(",p=").unwrap().0;
        let auth = format!("{bare},{server_first},{without_proof}");
        let salted = pbkdf2(b"pencil", salt, 4096);
        let stored = Sha256::digest(hmac(&salted, b"Client Key"));
        let sig_in = hmac(&salted, b"Server Key");
        let sig = hmac(&sig_in, auth.as_bytes());
        let proof: Vec<u8> = hmac(&stored, auth.as_bytes());
        let client_key = hmac(&salted, b"Client Key");
        let want: Vec<u8> = client_key.iter().zip(&proof).map(|(a, b)| a ^ b).collect();
        assert_eq!(fin, format!("{without_proof},p={}", STANDARD.encode(want)));
        let sig = if forge { vec![0; 32] } else { sig };
        c.verify(format!("v={}", STANDARD.encode(sig)).as_bytes())
    }

    #[test]
    fn md5_known_vector() {
        // "md5" + md5(md5("secret" + "postgres").hex() + salt).hex(), computed with Python's hashlib.
        assert_eq!(
            md5_password("postgres", "secret", [1, 2, 3, 4]),
            "md5bb41a296aab6baccb36ff243a562abff"
        );
    }

    #[test]
    fn md5_has_expected_shape() {
        let h = md5_password("postgres", "secret", [1, 2, 3, 4]);
        assert!(h.starts_with("md5") && h.len() == 35);
        assert_ne!(h, md5_password("postgres", "secret", [1, 2, 3, 5]));
    }

    #[test]
    fn scram_full_exchange_succeeds() {
        exchange(false).unwrap();
    }

    #[test]
    fn scram_rejects_forged_signature() {
        assert!(exchange(true).is_err());
    }

    #[test]
    fn mechanism_list() {
        assert_eq!(
            pick_mechanism(b"SCRAM-SHA-256-PLUS\0SCRAM-SHA-256\0\0"),
            Ok(MECHANISM)
        );
        assert!(pick_mechanism(b"SCRAM-SHA-256-PLUS\0\0").is_err());
        assert!(pick_mechanism(b"\0").is_err());
    }
}
