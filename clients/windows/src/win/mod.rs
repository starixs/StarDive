//! The real Windows backends. Compiled on Windows only; every decision they
//! make lives in the OS-neutral modules next to this one, tested on any OS.

pub mod audio;
pub mod ax;
pub mod ax_guard;
pub mod capture;
pub mod catalog;
mod clipboard;
pub mod d3d_tile_diff;
pub mod desktop_guard;
mod explorer;
pub mod input;
pub mod interrupt;
pub mod jpeg;
mod launch;
pub mod monitor;
pub mod overlay;
pub mod probe;
mod review;

use std::os::windows::process::CommandExt;
use std::sync::Arc;
use std::sync::atomic::AtomicBool;
use std::{marker::PhantomData, rc::Rc};

use freefall_client_core::backend::Backends;
use windows::Win32::System::Com::{COINIT_MULTITHREADED, CoInitializeEx, CoUninitialize};
use windows::Win32::UI::HiDpi::{DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetProcessDpiAwarenessContext};

/// Keeps the current thread's COM apartment initialized until dropped.
///
/// The `Rc` marker prevents this guard from being sent to another thread.
#[must_use = "keep the COM apartment alive while using COM on this thread"]
pub struct ComApartment {
    _thread_bound: PhantomData<Rc<()>>,
}

impl Drop for ComApartment {
    fn drop(&mut self) {
        // SAFETY: this guard is created only after successful initialization
        // and cannot be sent to another thread.
        unsafe { CoUninitialize() };
    }
}

/// Sets process-wide DPI awareness and initializes an MTA COM apartment
/// on the calling thread. Keep the returned guard alive while using COM.
pub fn init() -> Result<ComApartment, String> {
    // SAFETY: process-wide setting, called before any window or COM object.
    unsafe {
        // Fails when already set (by a manifest): fine either way.
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    }
    initialize_com()
}

/// Initialize COM on the calling thread and retain its lifetime in a guard.
fn initialize_com() -> Result<ComApartment, String> {
    // SAFETY: CoInitializeEx initializes the current thread's COM apartment.
    let hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
    if hr.is_err() {
        return Err(format!("COM: {}", windows::core::Error::from(hr)));
    }
    Ok(ComApartment {
        _thread_bound: PhantomData,
    })
}

pub(super) fn spawn_breakaway(
    cmd: &mut std::process::Command,
    base_flags: u32,
) -> std::io::Result<std::process::Child> {
    crate::spawn_breakaway_with(base_flags, |flags| cmd.creation_flags(flags).spawn())
}

/// Capture, UI Automation, input and the process probe for single-screen mode.
/// Reads `STARDIVE_DISPLAY` as a CLI fallback and pins input strictly to the
/// selected monitor.
pub fn backends(background: bool) -> Result<Backends, String> {
    let capture = capture::WinCapture::new()?;
    let display_spec = capture.selected_display_spec();
    let exclude_capture = std::env::var("STARDIVE_OVERLAY_VISIBLE").as_deref() != Ok("1");
    Ok(Backends {
        capture: Box::new(capture),
        ax: Box::new(ax::WinAx::with_display(background, display_spec.clone())?),
        input: Box::new(input::WinInput::with_display(display_spec.clone())),
        probe: Box::new(probe::WinProbe::with_display(display_spec)),
        overlay: Some(Box::new(overlay::WinOverlay::new(exclude_capture))),
    })
}

/// Like [`backends`], optionally sharing an existing process-wide
/// [`overlay::NativeOverlayService`] (e.g. Tauri's single DirectComposition overlay)
/// and configuring an explicit display specification without touching `STARDIVE_DISPLAY`.
pub fn backends_with_overlay(
    background: bool,
    shared_overlay: Option<overlay::NativeOverlayService>,
    display_key: Option<&str>,
) -> Result<Backends, String> {
    backends_with_overlay_and_cruise(
        background,
        shared_overlay,
        display_key,
        Arc::new(AtomicBool::new(false)),
    )
}

/// Like [`backends_with_overlay`], passing a live atomic flag that toggles
/// StarDive `32x32`-aligned cruise frame sizing (`CAP-VISION-01`) on `WinCapture`.
pub fn backends_with_overlay_and_cruise(
    background: bool,
    shared_overlay: Option<overlay::NativeOverlayService>,
    display_key: Option<&str>,
    cruise_aligned: Arc<AtomicBool>,
) -> Result<Backends, String> {
    let capture = capture::WinCapture::new_with_options(display_key, cruise_aligned)?;
    let display_spec = display_key
        .map(str::to_owned)
        .or_else(|| capture.selected_display_spec());
    let exclude_capture = std::env::var("STARDIVE_OVERLAY_VISIBLE").as_deref() != Ok("1");
    let win_overlay = match shared_overlay {
        Some(service) => overlay::WinOverlay::from_service(service),
        None => overlay::WinOverlay::new(exclude_capture),
    };
    Ok(Backends {
        capture: Box::new(capture),
        ax: Box::new(ax::WinAx::with_display(background, display_spec.clone())?),
        input: Box::new(input::WinInput::with_display(display_spec.clone())),
        probe: Box::new(probe::WinProbe::with_display(display_spec)),
        overlay: Some(Box::new(win_overlay)),
    })
}

#[cfg(test)]
mod tests {
    use super::initialize_com;
    use windows::Win32::System::Com::{
        APTTYPE, APTTYPE_MTA, APTTYPEQUALIFIER, APTTYPEQUALIFIER_IMPLICIT_MTA, APTTYPEQUALIFIER_NONE,
        CoGetApartmentType,
    };

    fn current_apartment() -> windows::core::Result<(i32, i32)> {
        let mut apartment_type = APTTYPE(0);
        let mut qualifier = APTTYPEQUALIFIER(0);

        // SAFETY: both pointers refer to valid writable output values.
        unsafe {
            CoGetApartmentType(&mut apartment_type, &mut qualifier)?;
        }

        Ok((apartment_type.0, qualifier.0))
    }

    fn assert_uninitialized_or_implicit_mta() {
        match current_apartment() {
            Err(error) => assert_eq!(
                error.code(),
                windows::core::HRESULT(0x800401F0u32 as i32),
                "unexpected error querying COM apartment"
            ),
            Ok(state) => assert_eq!(
                state,
                (APTTYPE_MTA.0, APTTYPEQUALIFIER_IMPLICIT_MTA.0),
                "expected an implicit MTA"
            ),
        }
    }

    #[test]
    fn com_apartment_guards_balance_nested_initialization() {
        let _other = initialize_com().expect("parent COM initialization");

        std::thread::spawn(|| {
            assert_uninitialized_or_implicit_mta();

            let first = initialize_com().expect("first COM initialization");

            assert_eq!(
                current_apartment().expect("COM should be initialized"),
                (APTTYPE_MTA.0, APTTYPEQUALIFIER_NONE.0)
            );

            let second = initialize_com().expect("nested COM initialization");
            drop(second);

            assert_eq!(
                current_apartment().expect("first guard should keep COM initialized"),
                (APTTYPE_MTA.0, APTTYPEQUALIFIER_NONE.0)
            );

            drop(first);
            assert_uninitialized_or_implicit_mta();
        })
        .join()
        .expect("COM lifecycle test thread panicked");
    }
}
