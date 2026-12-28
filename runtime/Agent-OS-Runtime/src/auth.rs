//! Local Host credentials. Only an absent variable selects single-user mode.
//! Never log account data, deserializer errors or incoming authorization values.
use axum::http::{header::AUTHORIZATION, HeaderMap};
use serde::Deserialize;
use std::env::{self, VarError};

const INVALID: &str = "Invalid AGENT_OS_ACCOUNTS configuration";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Account {
    user_id: String,
    role: String,
    token: String,
}

pub(crate) struct Accounts(Vec<Account>);

impl Accounts {
    pub(crate) fn load() -> Result<Option<Self>, &'static str> {
        match env::var("AGENT_OS_ACCOUNTS") {
            Ok(raw) => Self::parse(&raw).map(Some),
            Err(VarError::NotPresent) => Ok(None),
            Err(VarError::NotUnicode(_)) => Err(INVALID),
        }
    }

    fn parse(raw: &str) -> Result<Self, &'static str> {
        let rows: Vec<Account> = serde_json::from_str(raw).map_err(|_| INVALID)?;
        if !(2..=3).contains(&rows.len()) || rows.iter().filter(|a| a.role == "admin").count() != 1
        {
            return Err(INVALID);
        }
        for (i, a) in rows.iter().enumerate() {
            if !crate::db::valid_name(&a.user_id)
                || !matches!(a.role.as_str(), "admin" | "user")
                || a.token.len() != 64
                || !a
                    .token
                    .bytes()
                    .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
                || rows[..i]
                    .iter()
                    .any(|b| b.user_id == a.user_id || b.token == a.token)
            {
                return Err(INVALID);
            }
        }
        Ok(Self(rows))
    }

    pub(crate) fn users(&self) -> Vec<(String, String)> {
        self.0
            .iter()
            .map(|a| (a.user_id.clone(), a.role.clone()))
            .collect()
    }

    pub(crate) fn authenticate(&self, headers: &HeaderMap) -> Option<String> {
        let mut values = headers.get_all(AUTHORIZATION).iter();
        let token = values.next()?.to_str().ok()?.strip_prefix("Bearer ")?;
        if values.next().is_some() || token.len() != 64 {
            return None;
        }
        // Compare the full fixed-length token for each account.
        let mut matched = None;
        for account in &self.0 {
            let diff = account
                .token
                .bytes()
                .zip(token.bytes())
                .fold(0u8, |acc, (a, b)| acc | (a ^ b));
            if diff == 0 {
                matched = Some(account.user_id.clone());
            }
        }
        matched
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};

    fn fixture() -> Value {
        json!([
            {"user_id":"alice", "role":"admin", "token":"a".repeat(64)},
            {"user_id":"bob", "role":"user", "token":"b".repeat(64)}
        ])
    }

    #[test]
    fn binds_tokens_to_registered_users_only() {
        let mut cfg = fixture();
        cfg.as_array_mut()
            .unwrap()
            .push(json!({"user_id":"eve","role":"user","token":"c".repeat(64)}));
        let accounts = Accounts::parse(&cfg.to_string()).unwrap();
        let mut h = HeaderMap::new();
        h.insert("x-user-id", "alice".parse().unwrap());
        for (i, (id, role)) in accounts.users().iter().enumerate() {
            let row = &cfg[i];
            assert_eq!(row["user_id"], id.as_str());
            assert_eq!(row["role"], role.as_str());
            let bearer = format!("Bearer {}", row["token"].as_str().unwrap());
            h.insert(AUTHORIZATION, bearer.parse().unwrap());
            assert_eq!(accounts.authenticate(&h).as_deref(), Some(id.as_str()));
        }
    }

    #[test]
    fn malformed_accounts_do_not_downgrade_or_echo_input() {
        for invalid in ["", "null", "[]", "[{}]", "not-json"] {
            assert_eq!(Accounts::parse(invalid).err(), Some(INVALID));
        }
        for (key, val) in [
            ("user_id", "alice".into()),
            ("user_id", " bob".into()),
            ("role", "admin".into()),
            ("role", "root".into()),
            ("token", "a".repeat(64)),
            ("token", "C".repeat(64)),
            ("token", "z".repeat(64)),
            ("token", "b".repeat(63)),
            ("extra", "sensitive".into()),
        ] {
            let mut cfg = fixture();
            cfg[1][key] = json!(val);
            assert_eq!(Accounts::parse(&cfg.to_string()).err(), Some(INVALID));
        }
    }

    #[test]
    fn rejects_missing_unknown_malformed_or_repeated_authorization() {
        let accounts = Accounts::parse(&fixture().to_string()).unwrap();
        let mut h = HeaderMap::new();
        h.insert("x-user-id", "alice".parse().unwrap());
        assert!(accounts.authenticate(&h).is_none());
        let a = "a".repeat(64);
        for invalid in [
            format!("Basic {a}"),
            format!("Bearer  {a}"),
            format!("Bearer {}b", "a".repeat(63)),
            format!("Bearer {a}, Bearer {a}"),
        ] {
            h.insert(AUTHORIZATION, invalid.parse().unwrap());
            assert!(accounts.authenticate(&h).is_none());
        }
        let ok = format!("Bearer {a}");
        h.insert(AUTHORIZATION, ok.parse().unwrap());
        h.append(AUTHORIZATION, ok.parse().unwrap());
        assert!(accounts.authenticate(&h).is_none());
    }
}
