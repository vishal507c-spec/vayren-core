use std::path::{Path, PathBuf};

fn fnv1a(bytes: &[u8], mut hash: u64) -> u64 {
    const PRIME: u64 = 0x00000100000001B3;
    for byte in bytes {
        hash ^= *byte as u64;
        hash = hash.wrapping_mul(PRIME);
    }
    hash
}

fn content_hash(inputs: &[PathBuf]) -> Option<u64> {
    let mut hash = 0xCBF29CE484222325u64;
    for input in inputs {
        hash = fnv1a(input.to_string_lossy().as_bytes(), hash);
        hash = fnv1a(&[0], hash);
        hash = fnv1a(&std::fs::read(input).ok()?, hash);
        hash = fnv1a(&[0], hash);
    }
    Some(hash)
}

fn sidecar(output: &Path) -> PathBuf {
    output.with_extension("hash")
}

fn up_to_date(output: &Path, inputs: &[PathBuf]) -> bool {
    let (Some(hash), Ok(recorded)) = (
        content_hash(inputs),
        std::fs::read_to_string(sidecar(output)),
    ) else {
        return false;
    };
    output.exists() && recorded.trim() == hash.to_string()
}

fn record(output: &Path, inputs: &[PathBuf]) {
    if let Some(hash) = content_hash(inputs) {
        let _ = std::fs::write(sidecar(output), hash.to_string());
    }
}

fn main() {
    let manifest = PathBuf::from(std::env::var("CARGO_MANIFEST_DIR").unwrap());
    let out_dir = PathBuf::from(std::env::var("OUT_DIR").unwrap());
    let out = out_dir.join("lab_host.rs");
    let rel_inputs = [
        "ui/lab_host.slint",
        "../vayren-shell/ui/lab.slint",
        "../vayren-shell/ui/lab_types.slint",
        "../vayren-shell/ui/lab_controls.slint",
        "../vayren-shell/ui/CommandBar.slint",
        "../vayren-shell/ui/LeftSidebar.slint",
        "../vayren-shell/ui/KpiStrip.slint",
        "../vayren-shell/ui/WorkspaceTabs.slint",
        "../vayren-shell/ui/SplitCodePane.slint",
        "../vayren-shell/ui/StatusBar.slint",
        "../vayren-shell/ui/components.slint",
        "../vayren-shell/ui/palette.slint",
        "build.rs",
    ];
    let mut inputs = Vec::with_capacity(rel_inputs.len());
    for rel in rel_inputs {
        println!("cargo:rerun-if-changed={rel}");
        inputs.push(manifest.join(rel));
    }
    if up_to_date(&out, &inputs) {
        println!("cargo:rustc-env=SLINT_INCLUDE_GENERATED={}", out.display());
    } else {
        slint_build::compile("ui/lab_host.slint").unwrap();
        record(&out, &inputs);
    }
}
