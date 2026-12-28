//! Opaque session metadata. No host paths, runnable jobs or credential material.
use crate::{db, resources, storage_error, Failure, Host, Subject};
use axum::{
    extract::{Query, State},
    http::StatusCode,
    Extension, Json,
};
use serde::Deserialize;
use serde_json::{json, Value};

type Reply = Result<Json<Value>, Failure>;
const MISSING: Failure = (StatusCode::NOT_FOUND, "未找到资源");
const INVALID: Failure = (StatusCode::BAD_REQUEST, "资源参数无效");

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Key {
    session: String,
    kind: String,
    name: String,
}
impl Key {
    fn check(&self) -> Result<(), Failure> {
        if !db::valid_name(&self.session) || !resources::valid(&self.kind, &self.name) {
            return Err(INVALID);
        }
        Ok(())
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Write {
    session: String,
    kind: String,
    name: String,
    value: String,
}

pub(crate) async fn get(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
    Query(key): Query<Key>,
) -> Reply {
    let uid = actor.0.ok_or(MISSING)?;
    key.check()?;
    let value = host
        .db
        .call(move |c| resources::get(c, &uid, &key.session, &key.kind, &key.name))
        .await
        .map_err(storage_error)?
        .ok_or(MISSING)?;
    Ok(Json(json!({"value":value})))
}

pub(crate) async fn put(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
    Json(input): Json<Write>,
) -> Reply {
    let uid = actor.0.ok_or(MISSING)?;
    let key = Key {
        session: input.session,
        kind: input.kind,
        name: input.name,
    };
    key.check()?;
    if input.value.len() > 16384 {
        return Err(INVALID);
    }
    let written = host
        .db
        .call(move |c| resources::put(c, &uid, &key.session, &key.kind, &key.name, &input.value))
        .await
        .map_err(storage_error)?;
    if !written {
        return Err(MISSING);
    }
    Ok(Json(json!({"ok":true})))
}
