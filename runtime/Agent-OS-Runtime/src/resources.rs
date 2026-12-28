//! Private metadata. Only the Host supplies the authenticated uid.
//! Neither names nor values are interpreted as filesystem paths or commands.
use crate::db::valid_name;
use rusqlite::{params, Connection, Error, OptionalExtension, Result};

pub(crate) fn init(c: &Connection) -> Result<()> {
    c.execute_batch(
        "CREATE TABLE IF NOT EXISTS session_resources (
            storage_key TEXT NOT NULL REFERENCES owned_sessions(storage_key),
            kind TEXT NOT NULL CHECK(kind IN ('memory','artifact','job')),
            name TEXT NOT NULL,
            value TEXT NOT NULL CHECK(length(CAST(value AS BLOB)) <= 16384),
            PRIMARY KEY(storage_key,kind,name)
        ) WITHOUT ROWID;",
    )
}

pub(crate) fn valid(kind: &str, name: &str) -> bool {
    matches!(kind, "memory" | "artifact" | "job")
        && valid_name(name)
        && !matches!(name, "." | "..")
        && !name.contains(['/', '\\'])
}

pub(crate) fn put(
    c: &Connection,
    uid: &str,
    session: &str,
    kind: &str,
    name: &str,
    value: &str,
) -> Result<bool> {
    if !valid_name(session) || !valid(kind, name) || value.len() > 16384 {
        return Err(Error::InvalidQuery);
    }
    // The same statement checks the binding and updates only the value.
    Ok(c.execute(
        "INSERT INTO session_resources(storage_key,kind,name,value)
         SELECT storage_key,?3,?4,?5 FROM owned_sessions
         WHERE owner_id=?1 AND public_name=?2
         ON CONFLICT(storage_key,kind,name) DO UPDATE SET value=excluded.value",
        params![uid, session, kind, name, value],
    )? == 1)
}

pub(crate) fn get(
    c: &Connection,
    uid: &str,
    session: &str,
    kind: &str,
    name: &str,
) -> Result<Option<String>> {
    if !valid_name(session) || !valid(kind, name) {
        return Err(Error::InvalidQuery);
    }
    c.query_row(
        "SELECT r.value FROM owned_sessions s JOIN session_resources r USING(storage_key)
         WHERE s.owner_id=?1 AND s.public_name=?2 AND r.kind=?3 AND r.name=?4",
        params![uid, session, kind, name],
        |r| r.get(0),
    )
    .optional()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture(c: &Connection) -> Result<()> {
        c.execute_batch(include_str!("schema.sql"))?;
        c.execute_batch(include_str!("../migrations/001_ownership.sql"))?;
        c.execute_batch(
            "INSERT INTO users VALUES('a','admin'),('b','user');
             INSERT INTO owned_sessions VALUES('ka','a','main'),('kb','b','main'),
                                               ('secret-key','b','private');",
        )?;
        init(c)
    }

    #[test]
    fn private_even_from_admin_and_internal_aliases() -> Result<()> {
        let c = Connection::open_in_memory()?;
        fixture(&c)?;
        for kind in ["memory", "artifact", "job"] {
            assert!(put(&c, "b", "private", kind, "x", "secret")?);
            for alias in ["private", "secret-key", "unregistered"] {
                assert_eq!(get(&c, "a", alias, kind, "x")?, None);
                assert!(!put(&c, "a", alias, kind, "x", "changed")?);
            }
            assert_eq!(
                get(&c, "b", "private", kind, "x")?.as_deref(),
                Some("secret")
            );
            assert!(put(&c, "a", "main", kind, "x", kind)?);
            assert!(put(&c, "b", "main", kind, "x", "other")?);
        }
        assert!(put(&c, "b", "main", "job", "x", "updated")?);
        for kind in ["memory", "artifact", "job"] {
            assert_eq!(get(&c, "a", "main", kind, "x")?.as_deref(), Some(kind));
            let expected = if kind == "job" { "updated" } else { "other" };
            assert_eq!(get(&c, "b", "main", kind, "x")?.as_deref(), Some(expected));
        }
        Ok(())
    }

    #[test]
    fn bounded_opaque_metadata() -> Result<()> {
        let c = Connection::open_in_memory()?;
        fixture(&c)?;
        for (kind, name) in [
            ("file", "x"),
            ("job", "../x"),
            ("artifact", ".."),
            ("memory", ""),
        ] {
            assert!(put(&c, "a", "main", kind, name, "x").is_err());
            assert!(get(&c, "a", "main", kind, name).is_err());
        }
        let data = "🟢".repeat(4096);
        assert!(put(&c, "a", "main", "memory", "x", &data)?);
        assert!(put(&c, "a", "main", "memory", "x", &format!("{data}x")).is_err());
        assert_eq!(get(&c, "a", "main", "memory", "x")?, Some(data));
        Ok(())
    }

    #[test]
    fn reopens_without_rebinding() -> Result<()> {
        let dir = std::env::temp_dir().join(format!(
            "aos-resources-{}-{}",
            std::process::id(),
            crate::db::now()
        ));
        std::fs::create_dir(&dir).unwrap();
        let file = dir.join("test.db");
        {
            let c = Connection::open(&file)?;
            fixture(&c)?;
            assert!(put(&c, "b", "main", "artifact", "x", "local")?);
        }
        {
            let c = Connection::open(&file)?;
            init(&c)?;
            assert_eq!(get(&c, "a", "main", "artifact", "x")?, None);
            assert_eq!(
                get(&c, "b", "main", "artifact", "x")?.as_deref(),
                Some("local")
            );
        }
        std::fs::remove_dir_all(dir).unwrap();
        Ok(())
    }
}
