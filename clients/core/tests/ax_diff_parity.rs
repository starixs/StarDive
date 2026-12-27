use freefall_client_core::ax_diff::{AxDiffTracker, AxTreeNode, PrunedAxNode, prune_ax_tree};
use serde::Deserialize;
use std::path::PathBuf;

#[derive(Deserialize)]
struct ParityFixture {
    frame: [i32; 2],
    max_nodes: usize,
    move_threshold_norm: i32,
    snapshot_1: AxTreeNode,
    snapshot_2: AxTreeNode,
    expected_pruned_1: Vec<PrunedAxNode>,
    expected_diff_1: Vec<String>,
    expected_diff_2: Vec<String>,
}

#[test]
fn rust_ax_diff_matches_golden_cross_platform_fixture() {
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let fixture_path = manifest_dir.join("../../tests/fixtures/ax_diff_parity.json");
    let raw = std::fs::read_to_string(&fixture_path)
        .unwrap_or_else(|e| panic!("failed to read {}: {e}", fixture_path.display()));
    let fixture: ParityFixture = serde_json::from_str(&raw).expect("valid fixture json");

    let pruned_1 = prune_ax_tree(
        &fixture.snapshot_1,
        fixture.frame[0],
        fixture.frame[1],
        fixture.max_nodes,
    );
    assert_eq!(pruned_1, fixture.expected_pruned_1);

    let mut tracker = AxDiffTracker::new(fixture.move_threshold_norm);
    assert_eq!(tracker.update(&pruned_1), fixture.expected_diff_1);
    assert!(tracker.update(&pruned_1).is_empty());

    let pruned_2 = prune_ax_tree(
        &fixture.snapshot_2,
        fixture.frame[0],
        fixture.frame[1],
        fixture.max_nodes,
    );
    assert_eq!(tracker.update(&pruned_2), fixture.expected_diff_2);
}

#[test]
fn rust_ax_diff_hardening_matches_cross_platform_contract() {
    let root = AxTreeNode {
        role: "AXWindow".into(),
        rect: Some(vec![0.0, 0.0, 100.0, 100.0]),
        children: Some(vec![
            AxTreeNode {
                role: "AXStaticText".into(),
                title: Some("OffscreenLabel".into()),
                rect: Some(vec![140.0, 10.0, 10.0, 10.0]),
                ..Default::default()
            },
            AxTreeNode {
                role: "field".into(),
                rect: Some(vec![10.0, 10.0, 20.0, 10.0]),
                ..Default::default()
            },
            AxTreeNode {
                role: "AXButton".into(),
                rect: Some(vec![10.0, 30.0, 20.0, 10.0]),
                children: Some(vec![
                    AxTreeNode {
                        role: "AXStaticText".into(),
                        title: Some("HiddenLabel".into()),
                        visible: Some(false),
                        rect: Some(vec![10.0, 30.0, 10.0, 10.0]),
                        ..Default::default()
                    },
                    AxTreeNode {
                        role: "AXStaticText".into(),
                        title: Some("ZeroLabel".into()),
                        rect: Some(vec![10.0, 30.0, 0.0, 10.0]),
                        ..Default::default()
                    },
                    AxTreeNode {
                        role: "AXLink".into(),
                        value: Some("https://example.invalid/?token=secret".into()),
                        rect: Some(vec![10.0, 30.0, 10.0, 10.0]),
                        ..Default::default()
                    },
                ]),
                ..Default::default()
            },
            AxTreeNode {
                role: "AXLink".into(),
                label: Some("https://example.invalid/?token=demo".into()),
                rect: Some(vec![40.0, 30.0, 20.0, 10.0]),
                ..Default::default()
            },
            AxTreeNode {
                role: "AXTextField".into(),
                title: Some("Secret".into()),
                value: Some("TopSecret".into()),
                secure: Some(true),
                rect: Some(vec![10.0, 50.0, 20.0, 10.0]),
                ..Default::default()
            },
        ]),
        ..Default::default()
    };

    let pruned = prune_ax_tree(&root, 100, 100, 60);
    assert!(pruned.iter().any(|n| n.role == "textfield" && n.name.is_empty()));
    assert!(pruned.iter().any(|n| n.role == "button" && n.name.is_empty()));
    assert!(pruned.iter().any(|n| n.role == "link" && n.name.is_empty()));
    assert!(
        !pruned.iter().any(|n| {
            n.value.contains("TopSecret") || n.name.contains("example.invalid") || n.name.contains("Label")
        })
    );

    // C4: cumulative 10-unit drift triggers update once delta > 12.
    let mut tracker = AxDiffTracker::new(12);
    let mk = |x| {
        vec![PrunedAxNode {
            role: "button".into(),
            name: "Go".into(),
            value: String::new(),
            enabled: true,
            layer: String::new(),
            x,
            y: 50,
        }]
    };
    assert_eq!(tracker.update(&mk(10)), vec!["+c1 button \"Go\" @10,50"]);
    assert!(tracker.update(&mk(20)).is_empty());
    assert_eq!(tracker.update(&mk(30)), vec!["~c1 button \"Go\" @30,50"]);
}
