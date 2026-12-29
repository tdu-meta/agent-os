//! Host-owned snapshots. The local model only receives the current prompt.
use crate::{db, storage_error, Failure, Host, Subject};
use axum::{
    extract::{Query, State},
    http::StatusCode,
    Extension, Json,
};
use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[derive(Serialize)]
pub(crate) struct Snapshot {
    pub revision: i64,
    task: Option<i64>,
    prompt: Option<String>,
    answer: Option<String>,
    pub session_note: Option<String>,
    pub review_md: Option<String>,
    memory_revision: i64,
    personal_memory: Option<String>,
}

pub(crate) fn latest(
    c: &Connection,
    owner: &str,
    session: &str,
) -> rusqlite::Result<Option<Snapshot>> {
    c.query_row(
        include_str!("checkpoint_sql/latest.sql"),
        params![owner, session],
        |row| {
            Ok(Snapshot {
                revision: row.get(0)?,
                task: row.get(1)?,
                prompt: row.get(2)?,
                answer: row.get(3)?,
                session_note: row.get(4)?,
                review_md: row.get(5)?,
                memory_revision: row.get(6)?,
                personal_memory: row.get(7)?,
            })
        },
    )
    .optional()
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Session {
    session: String,
}

const MISSING: Failure = (StatusCode::NOT_FOUND, "未找到会话");

pub(crate) async fn get(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
    Query(query): Query<Session>,
) -> Result<Json<Snapshot>, Failure> {
    let owner = actor.0.ok_or(MISSING)?;
    if !db::valid_name(&query.session) {
        return Err((StatusCode::BAD_REQUEST, "会话名无效"));
    }
    host.db
        .call(move |c| latest(c, &owner, &query.session))
        .await
        .map_err(storage_error)?
        .map(Json)
        .ok_or(MISSING)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct MemoryUpdate {
    expected_revision: i64,
    personal_memory: String,
}

pub(crate) async fn update_memory(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
    Json(input): Json<MemoryUpdate>,
) -> Result<Json<Value>, Failure> {
    let owner = actor.0.ok_or((StatusCode::NOT_FOUND, "未启用多用户模式"))?;
    let base = input.expected_revision;
    if !(0..i64::MAX).contains(&base) || input.personal_memory.len() > 16384 {
        return Err((StatusCode::BAD_REQUEST, "个人记忆版本或长度无效"));
    }
    let written = host
        .db
        .call(move |c| {
            c.execute(
                include_str!("checkpoint_sql/put_personal.sql"),
                params![owner, base, input.personal_memory],
            )
        })
        .await
        .map_err(storage_error)?;
    if written != 1 {
        return Err((StatusCode::CONFLICT, "个人记忆版本已更新，请重新读取"));
    }
    Ok(Json(json!({"memory_revision": base + 1})))
}
