//! Authenticated request boundary for the separate multi-user database.
use crate::db::{self, Event, Input, Receipt};
use rusqlite::{params, Connection, Error, OptionalExtension, Result};

#[derive(Debug)]
pub(crate) struct Principal {
    owner: String,
    admin: bool,
}

impl Principal {
    /// The caller authenticates the user. Never pass an ID from a message
    /// body. Resolve a new principal for each request and permission check.
    pub(crate) fn from_verified(c: &Connection, user_id: &str) -> Result<Self> {
        if !db::valid_name(user_id) {
            return Err(Error::InvalidQuery);
        }
        let role: String = c.query_row(include_str!("owned_sql/role.sql"), [user_id], |row| {
            row.get(0)
        })?;
        let admin = match role.as_str() {
            "admin" => true,
            "user" => false,
            _ => return Err(Error::InvalidQuery),
        };
        Ok(Self {
            owner: user_id.to_owned(),
            admin,
        })
    }

    pub(crate) fn is_admin(&self) -> bool {
        self.admin
    }

    fn storage_key(&self, c: &Connection, name: &str) -> Result<String> {
        let lookup = || {
            c.query_row(
                include_str!("owned_sql/lookup.sql"),
                params![self.owner, name],
                |row| row.get::<_, String>(0),
            )
        };
        if let Some(key) = lookup().optional()? {
            return Ok(key);
        }
        // Another writer may have registered the pair in the meantime.
        // Neither path accepts a client-supplied internal key.
        match c
            .query_row(
                include_str!("owned_sql/create.sql"),
                params![self.owner, name],
                |row| row.get::<_, String>(0),
            )
            .optional()?
        {
            Some(key) => Ok(key),
            None => lookup(),
        }
    }

    pub(crate) fn submit(&self, c: &Connection, mut input: Input) -> Result<Option<Receipt>> {
        if !input.valid() {
            return Err(Error::InvalidQuery);
        }
        // db::submit owns its transaction. A failed first submission may
        // leave an immutable, empty mapping, invisible to sessions() and
        // reusable by the same owner on their next request.
        input.session = self.storage_key(c, &input.session)?;
        db::submit_inner(c, input, Some(self.owner.as_str()))
    }

    pub(crate) fn events(&self, c: &Connection, session: &str, after: i64) -> Result<Vec<Event>> {
        if !db::valid_name(session) || after < 0 {
            return Err(Error::InvalidQuery);
        }
        let mut stmt = c.prepare(include_str!("owned_sql/events.sql"))?;
        let rows = stmt.query_map(params![self.owner, session, after], |row| {
            Ok(Event {
                seq: row.get(0)?,
                session: row.get(1)?,
                task: row.get(2)?,
                at: row.get(3)?,
                role: row.get(4)?,
                stage: row.get(5)?,
                text: row.get(6)?,
                progress: row.get(7)?,
            })
        })?;
        rows.collect()
    }

    pub(crate) fn sessions(&self, c: &Connection) -> Result<Vec<String>> {
        let mut stmt = c.prepare(include_str!("owned_sql/sessions.sql"))?;
        let names = stmt.query_map([self.owner.as_str()], |row| row.get::<_, String>(0))?;
        names.collect()
    }
}
