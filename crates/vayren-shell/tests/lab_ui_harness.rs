//! Strategy Lab runtime UI harness: element tree / hit target scenarios on
//! the Slint testing backend, sequentially in one process (the platform is
//! process-global).

#[path = "lab_validation.rs"]
mod lab_validation;

#[test]
fn lab_ui_runtime_scenarios_in_order() {
    lab_validation::run_all();
}
