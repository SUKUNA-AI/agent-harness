//! The actual executable, not a replacement/mock dispatch.
use serde_json::{json, Value};
use std::io::Write;
use std::process::{Command, Stdio};

fn invoke(args: &[&str], raw: &[u8]) -> std::process::Output {
    let mut child = Command::new(env!("CARGO_BIN_EXE_harness-native"))
        .args(args).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped())
        .spawn().unwrap();
    child.stdin.take().unwrap().write_all(raw).unwrap();
    child.wait_with_output().unwrap()
}
fn request() -> Value {
    json!({"protocol_version":2,"operation":"capabilities","operation_version":1,
        "request_id":"wire-1","budget":{"timeout_ms":100,"max_response_bytes":1024},"input":{}})
}

#[test]
fn executable_keeps_v1_info_and_explicitly_selects_v2() {
    let legacy = invoke(&[], br#"{"operation":"info"}"#);
    assert!(legacy.status.success()); assert!(legacy.stderr.is_empty());
    assert_eq!(serde_json::from_slice::<Value>(&legacy.stdout).unwrap(),
        json!({"schema_version":1,"protocol_version":1,"version":env!("CARGO_PKG_VERSION"),"operations":["snapshot","repomap"]}));
    let raw=serde_json::to_vec(&request()).unwrap();
    let wrong_mode=invoke(&[],&raw);
    assert!(!wrong_mode.status.success());
    assert_eq!(serde_json::from_slice::<Value>(&wrong_mode.stdout).unwrap()["error"],"unsupported native protocol version");
    let new=invoke(&["--protocol-version","2"],&raw);
    assert!(new.status.success()); assert!(new.stderr.is_empty());
    assert!(new.stdout.len() <= 1024); assert!(new.stdout.ends_with(b"\n"));
    let value:Value=serde_json::from_slice(&new.stdout).unwrap();
    assert_eq!(value["request_id"],"wire-1"); assert_eq!(value["ok"],true);
}

#[test]
fn executable_rejects_duplicate_unknown_and_oversize_without_echoing_input() {
    let mut v=request(); v["input"]=json!({"secret-marker":"not-an-operation-input"});
    for raw in [serde_json::to_vec(&v).unwrap(),
        br#"{"protocol_version":2,"protocol_version":2,"private":"secret-marker"}"#.to_vec(),
        vec![b' ';65_537]] {
        let out=invoke(&["--protocol-version","2"],&raw);
        assert!(!out.status.success()); assert!(out.stderr.is_empty());
        assert!(out.stdout.len() <= 4096);
        let value:Value=serde_json::from_slice(&out.stdout).unwrap();
        assert_eq!(value["ok"],false); assert!(value.get("output").is_none());
        assert!(!String::from_utf8(out.stdout).unwrap().contains("secret-marker"));
    }
}

#[test]
fn executable_rejects_unknown_cli_mode_before_reading_stdin() {
    let out=invoke(&["--protocol-version","3"],b"");
    assert_eq!(out.status.code(),Some(2)); assert!(out.stdout.is_empty());
}

const STREAM: &[&str] = &["--protocol-version", "2", "--stream"];

fn operation(name: &str, input: Value) -> Value {
    let mut v = request();
    v["operation"] = json!(name);
    v["input"] = input;
    v["budget"] = json!({"timeout_ms":5000, "max_response_bytes":65536});
    v
}

#[test]
fn executable_reuses_process_but_never_policy_state() {
    let mut raw = Vec::new();
    for (i, source) in [
        "state='helper'; return state",
        "return state",
        "return os.execute('secret-marker')",
        "while true do end",
        "return context.role",
    ].iter().enumerate() {
        let mut v = operation("lua_policy", json!({"source":source,"context":{"role":"owner"}}));
        v["request_id"] = json!(format!("lua-{i}"));
        serde_json::to_writer(&mut raw, &v).unwrap();
        raw.push(b'\n');
    }
    let out = invoke(STREAM, &raw);
    assert!(out.status.success());
    assert!(out.stderr.is_empty());
    let lines = String::from_utf8(out.stdout).unwrap();
    assert!(!lines.contains("secret-marker"));
    let rows: Vec<Value> = lines.lines().map(|line| serde_json::from_str(line).unwrap()).collect();
    assert_eq!(rows.len(), 5);
    assert_eq!(rows[0]["output"]["role"], "helper");
    for row in &rows[1..4] {
        assert_eq!(row["ok"], false);
        assert!(row.get("output").is_none());
    }
    assert_eq!(rows[4]["request_id"], "lua-4");
    assert_eq!(rows[4]["output"]["role"], "owner");
}

#[test]
fn stream_rejects_partial_and_overlong_records_without_dispatching_suffix() {
    let valid = serde_json::to_vec(&request()).unwrap();
    let oversized = [vec![b' '; 65536], b"\n".to_vec(), valid.clone(), b"\n".to_vec()].concat();
    for raw in [valid, oversized] {
        let out = invoke(STREAM, &raw);
        assert_eq!(out.status.code(), Some(1));
        let value: Value = serde_json::from_slice(&out.stdout).unwrap();
        assert_eq!(value["ok"], false);
    }
}

#[test]
fn executable_batches_exact_order_unicode_and_fails_without_partial_results() {
    use sha2::{Digest, Sha256};
    let dir = tempfile::tempdir().unwrap();
    let a = dir.path().join("я.txt");
    let b = dir.path().join("empty.txt");
    let data = vec![b'x'; 65_537];
    std::fs::write(&a, &data).unwrap();
    std::fs::write(&b, b"").unwrap();
    let call = |input| {
        let request = operation("hash_files", input);
        let raw = serde_json::to_vec(&request).unwrap();
        let out = invoke(&["--protocol-version", "2"], &raw);
        assert!(out.stderr.is_empty());
        let row: Value = serde_json::from_slice(&out.stdout).unwrap();
        assert_eq!(row["ok"], out.status.success());
        row
    };
    let out = call(json!({"paths":[b, a], "max_bytes":data.len()}));
    assert_eq!(out["output"]["files"], json!([
        {"path":b,"sha256":format!("{:x}",Sha256::digest([])),"bytes":0},
        {"path":a,"sha256":format!("{:x}",Sha256::digest(&data)),"bytes":data.len()}
    ]));
    for bad in [
        json!({"paths":[b, a], "max_bytes":data.len()-1}),
        json!({"paths":[b, dir.path()], "max_bytes":1}),
        json!({"paths":[b], "max_bytes":1, "extra":true}),
        json!({"paths":[b], "max_bytes":true}),
        json!({"paths":["relative"], "max_bytes":1}),
        json!({"paths":[], "max_bytes":1}),
    ] {
        let row = call(bad);
        assert_eq!(row["ok"], false);
        assert!(row.get("output").is_none());
        assert!(!row.to_string().contains("empty.txt"));
    }
    #[cfg(unix)]
    {
        let link = dir.path().join("alias");
        std::os::unix::fs::symlink(&b, &link).unwrap();
        assert_eq!(call(json!({"paths":[link], "max_bytes":1}))["ok"], false);
    }
    #[cfg(windows)]
    {
        let ads = format!("{}:extra", a.display());
        assert_eq!(call(json!({"paths":[ads], "max_bytes":1}))["ok"], false);
    }
}
