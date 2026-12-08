//! Proxyman: `sentry-cli debug-files upload` and SQLite's one write lock
//! (PROXYMAN.md, "Debug file uploads failing with database is locked").
//!
//! An upload runs while the server stores events and the assembly worker
//! stores files, and SQLite lets one of them write at a time. Kept out of
//! upstream's test files so a merge from upstream never conflicts with them.

#![cfg(feature = "sqlite")]

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use actix_web::test;
use bytes::Bytes;
use rustrak::db::DbPool;
use rustrak::error::AppResult;
use rustrak::models::source_file::{AssembleResponse, DIF_JOB_KIND};
use rustrak::models::CreateProject;
use rustrak::services::sourcemap::{enqueue_assembly, store_chunks, NewJob};
use rustrak::services::{LocalSourceMapStore, ProjectService, SourceMapStore, StoreError};
use rustrak::workers::sourcemap_assembly::{AssemblyQueue, AssemblyWorker};
use serde_json::{json, Value};
use sha1::{Digest as _, Sha1};

use crate::common::{create_test_token, TestDb};

const MAPPING_UUID: &str = "11111111-2222-3333-4444-555555555555";

const MAPPING: &[u8] = b"com.example.Greeter -> a.a:
    1:1:java.lang.String greet(java.lang.String):6:6 -> a
";

fn sha1_hex(data: &[u8]) -> String {
    hex::encode(Sha1::digest(data))
}

fn mapping_name() -> String {
    format!("/proguard/{MAPPING_UUID}.txt")
}

/// A pool built the way the server builds it (`db::create_pool`): WAL, the
/// shipped `busy_timeout` and several connections. The test pool has one
/// connection, so nothing in it ever waits for the lock.
async fn production_pool(path: &Path) -> DbPool {
    let config = rustrak::config::DatabaseConfig {
        url: format!("sqlite://{}?mode=rwc", path.display()),
        max_connections: 5,
        min_connections: 1,
        acquire_timeout: Duration::from_secs(5),
        idle_timeout: Duration::from_secs(600),
        max_lifetime: Duration::from_secs(1800),
    };
    let pool = rustrak::db::create_pool(&config)
        .await
        .expect("production pool must open");
    rustrak::db::run_migrations(&pool)
        .await
        .expect("migrations must run");
    pool
}

async fn project(pool: &DbPool, slug: &str) -> i32 {
    ProjectService::create(
        pool,
        CreateProject {
            name: slug.to_string(),
            slug: Some(slug.to_string()),
            platform: None,
        },
    )
    .await
    .expect("project creation must succeed")
    .id
}

async fn store_chunk(pool: &DbPool, data: &[u8]) -> String {
    let checksum = sha1_hex(data);
    store_chunks(pool, vec![(checksum.clone(), data.to_vec())], 10 << 20)
        .await
        .expect("store_chunks must succeed");
    checksum
}

/// The mapping, in one chunk, assembled for `project_id`.
async fn enqueue_mapping(
    pool: &DbPool,
    project_id: i32,
    chunk: &str,
) -> AppResult<AssembleResponse> {
    let name = mapping_name();
    enqueue_assembly(
        pool,
        &AssemblyQueue::default(),
        project_id,
        NewJob {
            checksum: chunk,
            chunks: &[chunk.to_string()],
            kind: DIF_JOB_KIND,
            name: Some(&name),
            debug_id: None,
        },
    )
    .await
}

/// An assemble request waits for another writer (the digest, the assembly
/// worker) instead of failing with "database is locked". It reads (are the
/// chunks all there?) before it writes the job, and SQLite answers a
/// transaction that read first and then asks for the write lock with
/// SQLITE_BUSY at once, without waiting out `busy_timeout`. In production
/// that was a 500 within milliseconds on `debug-files upload`.
#[actix_web::test]
async fn an_assemble_waits_for_the_write_lock() {
    let dir = tempfile::TempDir::new().expect("temp dir");
    let pool = production_pool(&dir.path().join("assemble.db")).await;
    let project_id = project(&pool, "difs-busy").await;
    let chunk = store_chunk(&pool, MAPPING).await;
    // Open the connections a busy server already has: opening one waits for
    // the write lock, which would hide the failure.
    let mut open = Vec::new();
    for _ in 0..3 {
        open.push(pool.acquire().await.expect("connection must open"));
    }
    drop(open);

    let (held_tx, held_rx) = tokio::sync::oneshot::channel();
    let holder = tokio::spawn({
        let pool = pool.clone();
        async move {
            let tx = rustrak::db::begin_write(&pool)
                .await
                .expect("holder must take the write lock");
            let _ = held_tx.send(());
            tokio::time::sleep(Duration::from_millis(500)).await;
            tx.commit().await.expect("holder must commit");
        }
    });
    held_rx.await.expect("holder must signal");

    let result = enqueue_mapping(&pool, project_id, &chunk).await;
    holder.await.expect("holder task panicked");

    let response =
        result.expect("the assemble must wait its turn, not fail with a locked database");
    assert_eq!(response.state, "created");
}

async fn assemble(db: &TestDb, token: &str, slug: &str, body: Value) -> Value {
    let app = crate::common::app_with_config(&db.pool, crate::common::config()).await;
    let req = test::TestRequest::post()
        .uri(&format!(
            "/api/0/projects/my-org/{slug}/files/difs/assemble/"
        ))
        .insert_header(("Authorization", format!("Bearer {token}")))
        .set_json(body)
        .to_request();
    test::call_and_read_body_json(&app, req).await
}

/// Deleting a chunk frees up to 10 MB of database pages, over a second each
/// on a small disk, and every other writer waits for it. So a job commits
/// before its chunks go, each in a statement of its own: the write lock is
/// let go between them, and a chunk that cannot be deleted leaves the job
/// finished.
#[actix_web::test]
async fn a_job_commits_before_its_chunks_are_deleted() {
    let db = TestDb::new().await;
    let token = create_test_token(&db.pool).await;
    let project_id = project(&db.pool, "difs-cleanup").await;
    let (head, tail) = MAPPING.split_at(MAPPING.len() / 2);
    let first = store_chunk(&db.pool, head).await;
    let second = store_chunk(&db.pool, tail).await;
    sqlx::query(sqlx::AssertSqlSafe(format!(
        "CREATE TRIGGER keep_chunk BEFORE DELETE ON chunk WHEN OLD.checksum = '{second}' \
         BEGIN SELECT RAISE(ABORT, 'chunk is in use'); END"
    )))
    .execute(&db.pool)
    .await
    .unwrap();
    let checksum = sha1_hex(MAPPING);
    let body = json!({checksum.clone(): {
        "name": mapping_name(),
        "chunks": [first, second.clone()]
    }});

    let created = assemble(&db, &token, "difs-cleanup", body.clone()).await;
    assert_eq!(created[&checksum]["state"], "created", "{created}");
    let files = tempfile::TempDir::new().expect("temp dir");
    AssemblyWorker::new(
        db.pool.clone(),
        Arc::new(LocalSourceMapStore::new(files.path())),
        100 << 20,
    )
    .run_once()
    .await
    .expect("worker poll must succeed");
    let done = assemble(&db, &token, "difs-cleanup", body).await;

    assert_eq!(done[&checksum]["state"], "ok", "{done}");
    let stored: i64 =
        sqlx::query_scalar("SELECT COUNT(*) FROM source_file_metadata WHERE project_id = $1")
            .bind(project_id)
            .fetch_one(&db.pool)
            .await
            .unwrap();
    assert_eq!(stored, 2, "the mapping and its cache");
    let left: Vec<String> = sqlx::query_scalar("SELECT checksum FROM chunk")
        .fetch_all(&db.pool)
        .await
        .unwrap();
    assert_eq!(left, [second]);
}

/// A store that records, at each write, whether another connection holds
/// the database's write lock.
struct LockProbe {
    inner: LocalSourceMapStore,
    database: PathBuf,
    locked: Mutex<Vec<bool>>,
}

#[async_trait::async_trait]
impl SourceMapStore for LockProbe {
    async fn put(&self, key: &str, data: Bytes) -> Result<(), StoreError> {
        use sqlx::ConnectOptions as _;
        let mut conn = sqlx::sqlite::SqliteConnectOptions::new()
            .filename(&self.database)
            .busy_timeout(Duration::ZERO)
            .connect()
            .await
            .expect("probe must connect");
        let free = sqlx::query("BEGIN IMMEDIATE")
            .execute(&mut conn)
            .await
            .is_ok();
        if free {
            sqlx::query("ROLLBACK").execute(&mut conn).await.unwrap();
        }
        self.locked.lock().unwrap().push(!free);
        self.inner.put(key, data).await
    }

    async fn get(&self, key: &str) -> Result<Bytes, StoreError> {
        self.inner.get(key).await
    }

    async fn exists(&self, key: &str) -> Result<bool, StoreError> {
        self.inner.exists(key).await
    }

    async fn delete(&self, key: &str) -> Result<(), StoreError> {
        self.inner.delete(key).await
    }
}

/// The files a job stores (a mapping and its cache, a dSYM and its
/// SymCaches, tens of MB) are on disk before it takes the write lock, so no
/// other writer waits on the disk.
#[actix_web::test]
async fn a_job_writes_its_files_before_it_takes_the_write_lock() {
    let dir = tempfile::TempDir::new().expect("temp dir");
    let database = dir.path().join("probe.db");
    let pool = production_pool(&database).await;
    let project_id = project(&pool, "difs-probe").await;
    let chunk = store_chunk(&pool, MAPPING).await;
    enqueue_mapping(&pool, project_id, &chunk)
        .await
        .expect("the job must be queued");
    let probe = Arc::new(LockProbe {
        inner: LocalSourceMapStore::new(dir.path().join("files")),
        database,
        locked: Mutex::new(Vec::new()),
    });

    AssemblyWorker::new(pool.clone(), probe.clone(), 100 << 20)
        .run_once()
        .await
        .expect("worker poll must succeed");

    let state: String = sqlx::query_scalar("SELECT state FROM assembly_jobs")
        .fetch_one(&pool)
        .await
        .unwrap();
    assert_eq!(state, "ok");
    // The mapping and its cache.
    assert_eq!(*probe.locked.lock().unwrap(), [false, false]);
}
