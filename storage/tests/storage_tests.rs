use std::path::PathBuf;

use agent_tunnel_storage::auth::{compute_signature, now_unix_sec};
use agent_tunnel_storage::build_storage_router;
use agent_tunnel_storage::config::StorageConfig;
use axum::body::Body;
use axum::http::{Request, StatusCode};
use http_body_util::BodyExt;
use serde_json::Value;
use tempfile::TempDir;
use tower::ServiceExt;

const TEST_SECRET: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

fn test_cfg(dir: &TempDir) -> StorageConfig {
    StorageConfig {
        data_dir: dir.path().to_path_buf(),
        secret: TEST_SECRET.to_string(),
        max_upload_bytes: 64 * 1024 * 1024,
        ..StorageConfig::default()
    }
}

async fn body_bytes(resp: axum::response::Response) -> Vec<u8> {
    resp.into_body().collect().await.unwrap().to_bytes().to_vec()
}

#[test]
fn golden_presign_vectors_match_protocol_json() {
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let proto_path = manifest_dir.join("../protocol/storage_presign.json");
    let raw = std::fs::read_to_string(&proto_path).expect("read protocol/storage_presign.json");
    let doc: Value = serde_json::from_str(&raw).expect("parse protocol json");
    let secret = doc["golden_vectors"]["secret"].as_str().unwrap();
    let cases = doc["golden_vectors"]["cases"].as_array().unwrap();
    assert!(cases.len() >= 4);

    for case in cases {
        let method = case["method"].as_str().unwrap();
        let path = case["path"].as_str().unwrap();
        let exp = case["exp"].as_i64().unwrap();
        let max_bytes = case["max_bytes"].as_u64().filter(|&v| v > 0);
        let ct = case["ct"].as_str().unwrap();
        let disp = case["disp"].as_str().unwrap();
        let fn_val = case["fn"].as_str().unwrap();
        let expected_sig = case["sig"].as_str().unwrap();

        let got = compute_signature(secret, method, path, exp, max_bytes, ct, disp, fn_val);
        assert_eq!(
            got,
            expected_sig,
            "mismatch on golden vector {}",
            case["name"]
        );
    }
}

#[tokio::test]
async fn single_put_range_get_and_security_headers() {
    let tmp = TempDir::new().unwrap();
    let (app, _) = build_storage_router(test_cfg(&tmp)).unwrap();
    let exp = now_unix_sec() + 3600;

    // 1. PUT a payload via presigned URL
    let path = "/v1/blobs/sess_demo01/in/med_img001";
    let payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ";
    let sig = compute_signature(TEST_SECRET, "PUT", path, exp, Some(1024), "", "", "");
    let put_uri = format!("{path}?exp={exp}&max_bytes=1024&sig={sig}");
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("PUT")
                .uri(&put_uri)
                .body(Body::from(payload.as_slice()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::CREATED);
    let put_json: Value = serde_json::from_slice(&body_bytes(resp).await).unwrap();
    assert_eq!(put_json["size_bytes"].as_u64().unwrap(), payload.len() as u64);
    assert_eq!(put_json["sha256"].as_str().unwrap().len(), 64);

    // 2. Reject tampered signature
    let bad_uri = format!("{path}?exp={exp}&max_bytes=2048&sig={sig}");
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("PUT")
                .uri(&bad_uri)
                .body(Body::from("nope"))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::FORBIDDEN);

    // 3. Reject oversized payload against max_bytes
    let tiny_sig = compute_signature(TEST_SECRET, "PUT", path, exp, Some(5), "", "", "");
    let tiny_uri = format!("{path}?exp={exp}&max_bytes=5&sig={tiny_sig}");
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("PUT")
                .uri(&tiny_uri)
                .body(Body::from("123456"))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::PAYLOAD_TOO_LARGE);

    // 4. GET with HTTP 206 Range (middle slice)
    let get_sig = compute_signature(
        TEST_SECRET,
        "GET",
        path,
        exp,
        None,
        "video/mp4",
        "inline",
        "clip.mp4",
    );
    let get_uri = format!("{path}?exp={exp}&ct=video%2Fmp4&disp=inline&fn=clip.mp4&sig={get_sig}");
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("GET")
                .uri(&get_uri)
                .header("range", "bytes=10-15")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::PARTIAL_CONTENT);
    assert_eq!(
        resp.headers().get("content-range").unwrap(),
        "bytes 10-15/36"
    );
    assert_eq!(
        resp.headers().get("content-disposition").unwrap(),
        "inline; filename=\"clip.mp4\""
    );
    assert_eq!(resp.headers().get("x-content-type-options").unwrap(), "nosniff");
    assert_eq!(body_bytes(resp).await, b"ABCDEF");

    // 5. Out-of-bounds Range returns 416
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("GET")
                .uri(&get_uri)
                .header("range", "bytes=999-1000")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::RANGE_NOT_SATISFIABLE);

    // 6. Defense-in-depth XSS check: SVG forced to attachment + sandbox CSP even if disp=inline!
    let svg_sig = compute_signature(
        TEST_SECRET,
        "GET",
        path,
        exp,
        None,
        "image/svg+xml",
        "inline",
        "evil.svg",
    );
    let svg_uri = format!("{path}?exp={exp}&ct=image%2Fsvg%2Bxml&disp=inline&fn=evil.svg&sig={svg_sig}");
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("GET")
                .uri(&svg_uri)
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(
        resp.headers().get("content-disposition").unwrap(),
        "attachment; filename=\"evil.svg\""
    );
    assert_eq!(
        resp.headers().get("content-security-policy").unwrap(),
        "default-src 'none'; sandbox"
    );
}

#[tokio::test]
async fn resumable_chunked_upload_and_admin_lifecycle() {
    let tmp = TempDir::new().unwrap();
    let (app, _) = build_storage_router(test_cfg(&tmp)).unwrap();
    let exp = now_unix_sec() + 3600;

    let up_path = "/v1/uploads/sess_vid01/in/med_big001";
    let complete_path = "/v1/uploads/sess_vid01/in/med_big001/complete";
    let patch_sig = compute_signature(TEST_SECRET, "PATCH", up_path, exp, Some(1024), "", "", "");
    let head_sig = compute_signature(TEST_SECRET, "HEAD", up_path, exp, None, "", "", "");
    let comp_sig = compute_signature(TEST_SECRET, "POST", complete_path, exp, None, "", "", "");

    // Chunk 1 at offset 0
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("PATCH")
                .uri(format!("{up_path}?exp={exp}&max_bytes=1024&sig={patch_sig}"))
                .header("upload-offset", "0")
                .body(Body::from("hello-"))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::NO_CONTENT);
    assert_eq!(resp.headers().get("upload-offset").unwrap(), "6");

    // Wrong offset returns 409 with expected offset
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("PATCH")
                .uri(format!("{up_path}?exp={exp}&max_bytes=1024&sig={patch_sig}"))
                .header("upload-offset", "99")
                .body(Body::from("bad"))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::CONFLICT);
    assert_eq!(resp.headers().get("upload-offset").unwrap(), "6");

    // HEAD confirms current offset = 6
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("HEAD")
                .uri(format!("{up_path}?exp={exp}&sig={head_sig}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::NO_CONTENT);
    assert_eq!(resp.headers().get("upload-offset").unwrap(), "6");

    // Chunk 2 at offset 6
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("PATCH")
                .uri(format!("{up_path}?exp={exp}&max_bytes=1024&sig={patch_sig}"))
                .header("upload-offset", "6")
                .body(Body::from("world!"))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::NO_CONTENT);
    assert_eq!(resp.headers().get("upload-offset").unwrap(), "12");

    // Complete upload
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!("{complete_path}?exp={exp}&sig={comp_sig}"))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::CREATED);
    let info: Value = serde_json::from_slice(&body_bytes(resp).await).unwrap();
    assert_eq!(info["size_bytes"].as_u64().unwrap(), 12);

    // Desktop Admin GET reads full payload over LAN
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("GET")
                .uri("/v1/admin/blobs/sess_vid01/in/med_big001")
                .header("x-storage-token", TEST_SECRET)
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(body_bytes(resp).await, b"hello-world!");

    // Healthz reports 1 session & 12 bytes
    let resp = app
        .clone()
        .oneshot(Request::builder().method("GET").uri("/healthz").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let health: Value = serde_json::from_slice(&body_bytes(resp).await).unwrap();
    assert_eq!(health["sessions_count"].as_u64().unwrap(), 1);
    assert_eq!(health["disk_used_bytes"].as_u64().unwrap(), 12);

    // Admin DELETE session purges everything
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method("DELETE")
                .uri("/v1/admin/sessions/sess_vid01")
                .header("x-storage-token", TEST_SECRET)
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);

    // Blob is now 404
    let resp = app
        .oneshot(
            Request::builder()
                .method("GET")
                .uri("/v1/admin/blobs/sess_vid01/in/med_big001")
                .header("x-storage-token", TEST_SECRET)
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::NOT_FOUND);
}
