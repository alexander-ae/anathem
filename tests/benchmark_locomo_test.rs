//! The LoCoMo converter's abstention set: category 5 is not answerable, so it
//! cannot be scored by retrieval, but it is the one place the dataset asks
//! whether a system abstains. It goes to its own file instead of being
//! dropped with the case list.
use std::process::Command;

fn python() -> Option<String> {
    for c in ["python3", "python"] {
        if Command::new(c).arg("--version").output().is_ok_and(|o| o.status.success()) {
            return Some(c.to_string());
        }
    }
    eprintln!("no python on the PATH: skipping the LoCoMo converter test");
    None
}

const FIXTURE: &str = r#"[
  {
    "sample_id": "conv-1",
    "conversation": {
      "speaker_a": "Caroline",
      "speaker_b": "Melanie",
      "session_1_date_time": "1:56 pm on 8 May, 2023",
      "session_1": [
        {"speaker": "Caroline", "dia_id": "D1:1", "text": "I ran a charity race."},
        {"speaker": "Melanie", "dia_id": "D1:2", "text": "That is great!"}
      ]
    },
    "qa": [
      {"question": "When did Caroline run the charity race?", "answer": "7 May 2023",
       "evidence": ["D1:1"], "category": 4},
      {"question": "What did Caroline realize after her charity race?",
       "evidence": ["D1:1"], "category": 5, "adversarial_answer": "self-care is important"}
    ]
  }
]"#;

#[test]
fn the_adversarial_category_goes_to_its_own_file() {
    let Some(py) = python() else { return };
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("locomo.json");
    std::fs::write(&input, FIXTURE).unwrap();
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let out = Command::new(&py)
        .arg(root.join("tools/locomo_to_memories.py"))
        .arg(&input)
        .arg(dir.path().join("out"))
        .arg("--unit")
        .arg("session")
        .output()
        .expect("could not run the converter");
    assert!(out.status.success(), "the converter failed: {}", String::from_utf8_lossy(&out.stderr));

    let answerable: serde_json::Value = serde_json::from_str(
        &std::fs::read_to_string(dir.path().join("out/evalset.json")).unwrap()).unwrap();
    assert_eq!(answerable["cases"].as_array().unwrap().len(), 1,
               "category 5 is not a retrieval case");

    let set: serde_json::Value = serde_json::from_str(
        &std::fs::read_to_string(dir.path().join("out/evalset-abstention.json")).unwrap()).unwrap();
    let cases = set["cases"].as_array().unwrap();
    assert_eq!(cases.len(), 1, "the adversarial question has to survive: {set}");
    let c = &cases[0];
    assert_eq!(c["id"], "conv-1-1");
    assert_eq!(c["kind"], "adversarial");
    assert_eq!(c["adversarial_answer"], "self-care is important");
    assert!(c.get("expect_docs").is_none(), "there is nothing to retrieve: {c}");
}
