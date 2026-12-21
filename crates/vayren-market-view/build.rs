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
    let out = out_dir.join("market_host.rs");
    // The host window re-exports MarketScreen verbatim; Slint's own dependency
    // tracking misses the cross-crate import, so declare it explicitly and
    // verify by content hash so fresh CI checkouts never recompile unchanged UI.
    let rel_inputs = [
        "ui/market_host.slint",
        "../vayren-shell/ui/market.slint",
        "../vayren-shell/ui/palette.slint",
        "../vayren-shell/ui/components.slint",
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
        slint_build::compile("ui/market_host.slint").unwrap();
        record(&out, &inputs);
    }
}
