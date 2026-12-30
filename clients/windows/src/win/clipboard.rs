//! Publish either the brain-cut PNG crop (`cmd.image.png`) or a bounded crop
//! from the retained shared frame onto the Windows clipboard (`CF_DIB`).
use crate::frame::{self, Bgra};
use windows::Win32::{
    Foundation::{GlobalFree, HANDLE, HGLOBAL},
    Graphics::Imaging::{
        CLSID_WICImagingFactory, GUID_ContainerFormatPng, GUID_WICPixelFormat32bppBGRA, IWICImagingFactory,
        WICBitmapDitherTypeNone, WICBitmapPaletteTypeCustom, WICDecodeMetadataCacheOnDemand,
    },
    System::{
        Com::{CLSCTX_INPROC_SERVER, CoCreateInstance, STREAM_SEEK_SET, StructuredStorage::CreateStreamOnHGlobal},
        DataExchange::{CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData},
        Memory::{GMEM_MOVEABLE, GlobalAlloc, GlobalLock, GlobalUnlock},
        Ole::CF_DIB,
    },
    UI::WindowsAndMessaging::{CreateWindowExW, DestroyWindow, HWND_MESSAGE, WINDOW_EX_STYLE, WINDOW_STYLE},
};
use windows::core::w;

const MAX_CLIPBOARD_PNG_BYTES: usize = 16 * 1024 * 1024;
const MAX_CLIPBOARD_DIMENSION: u32 = 8192;
const PNG_SIGNATURE: [u8; 8] = [0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A];

fn dib_from_bgra(w: u32, h: u32, bgra: &[u8]) -> Option<Vec<u8>> {
    let expected = usize::try_from(w)
        .ok()?
        .checked_mul(usize::try_from(h).ok()?)?
        .checked_mul(4)?;
    if w == 0 || h == 0 || w > MAX_CLIPBOARD_DIMENSION || h > MAX_CLIPBOARD_DIMENSION || bgra.len() != expected {
        return None;
    }
    let data_len = i32::try_from(bgra.len()).ok()?;
    let width = i32::try_from(w).ok()?;
    let height = i32::try_from(h).ok()?;
    // BITMAPINFOHEADER, 32-bit BI_RGB, negative height = top-down packed rows.
    let mut bytes = Vec::with_capacity(40 + bgra.len());
    for n in [40, width, -height, 1 | (32 << 16), 0, data_len, 0, 0, 0, 0] {
        bytes.extend(n.to_le_bytes());
    }
    bytes.extend_from_slice(bgra);
    Some(bytes)
}

fn dib(src: &Bgra, [x, y, w, h]: [u32; 4]) -> Option<Vec<u8>> {
    if w == 0 || h == 0 || x.checked_add(w)? > src.width || y.checked_add(h)? > src.height {
        return None;
    }
    let image = frame::crop(src, [0., 0.], [x, y, w, h].map(f64::from)).ok()?;
    dib_from_bgra(w, h, &image.data)
}

fn decode_base64(input: &str) -> Result<Vec<u8>, String> {
    let mut filtered = Vec::with_capacity(input.len());
    for b in input.bytes() {
        if !b.is_ascii_whitespace() {
            filtered.push(b);
        }
    }
    if filtered.is_empty() || filtered.len() % 4 != 0 || (filtered.len() / 4) * 3 > MAX_CLIPBOARD_PNG_BYTES + 3 {
        return Err("copy_failed".into());
    }
    fn sextet(b: u8) -> Option<u8> {
        match b {
            b'A'..=b'Z' => Some(b - b'A'),
            b'a'..=b'z' => Some(b - b'a' + 26),
            b'0'..=b'9' => Some(b - b'0' + 52),
            b'+' => Some(62),
            b'/' => Some(63),
            _ => None,
        }
    }
    let mut out = Vec::with_capacity((filtered.len() / 4) * 3);
    let chunks = filtered.len() / 4;
    for (idx, chunk) in filtered.chunks_exact(4).enumerate() {
        let last = idx + 1 == chunks;
        let a = sextet(chunk[0]).ok_or("copy_failed")?;
        let b = sextet(chunk[1]).ok_or("copy_failed")?;
        match (chunk[2], chunk[3]) {
            (b'=', b'=') if last => {
                out.push((a << 2) | (b >> 4));
            }
            (_, b'=') if last => {
                let c = sextet(chunk[2]).ok_or("copy_failed")?;
                out.push((a << 2) | (b >> 4));
                out.push((b << 4) | (c >> 2));
            }
            (c_raw, d_raw) if c_raw != b'=' && d_raw != b'=' => {
                let c = sextet(c_raw).ok_or("copy_failed")?;
                let d = sextet(d_raw).ok_or("copy_failed")?;
                out.push((a << 2) | (b >> 4));
                out.push((b << 4) | (c >> 2));
                out.push((c << 6) | d);
            }
            _ => return Err("copy_failed".into()),
        }
    }
    if out.len() > MAX_CLIPBOARD_PNG_BYTES {
        return Err("copy_failed".into());
    }
    Ok(out)
}

fn decode_png_to_dib(png: &[u8]) -> Result<Vec<u8>, String> {
    if png.len() < PNG_SIGNATURE.len() || png.len() > MAX_CLIPBOARD_PNG_BYTES || png[..8] != PNG_SIGNATURE {
        return Err("copy_failed".into());
    }
    // SAFETY: every COM handle is thread-scoped and released on drop; buffer sizes are bounds-checked.
    unsafe {
        let stream = CreateStreamOnHGlobal(HGLOBAL::default(), true).map_err(|_| "copy_failed")?;
        let len_u32 = u32::try_from(png.len()).map_err(|_| "copy_failed")?;
        let mut written = 0u32;
        stream
            .Write(png.as_ptr().cast(), len_u32, Some(&mut written))
            .ok()
            .map_err(|_| "copy_failed")?;
        if written != len_u32 {
            return Err("copy_failed".into());
        }
        stream.Seek(0, STREAM_SEEK_SET, None).map_err(|_| "copy_failed")?;
        let factory: IWICImagingFactory =
            CoCreateInstance(&CLSID_WICImagingFactory, None, CLSCTX_INPROC_SERVER).map_err(|_| "copy_failed")?;
        let decoder = factory
            .CreateDecoderFromStream(&stream, std::ptr::null(), WICDecodeMetadataCacheOnDemand)
            .map_err(|_| "copy_failed")?;
        if decoder.GetContainerFormat().map_err(|_| "copy_failed")? != GUID_ContainerFormatPng {
            return Err("copy_failed".into());
        }
        let frame = decoder.GetFrame(0).map_err(|_| "copy_failed")?;
        let (mut w, mut h) = (0u32, 0u32);
        frame.GetSize(&mut w, &mut h).map_err(|_| "copy_failed")?;
        if w == 0 || h == 0 || w > MAX_CLIPBOARD_DIMENSION || h > MAX_CLIPBOARD_DIMENSION {
            return Err("copy_failed".into());
        }
        let converter = factory.CreateFormatConverter().map_err(|_| "copy_failed")?;
        converter
            .Initialize(
                &frame,
                &GUID_WICPixelFormat32bppBGRA,
                WICBitmapDitherTypeNone,
                None,
                0.0,
                WICBitmapPaletteTypeCustom,
            )
            .map_err(|_| "copy_failed")?;
        let stride = w.checked_mul(4).ok_or("copy_failed")?;
        let total = usize::try_from(stride)
            .ok()
            .and_then(|s| s.checked_mul(usize::try_from(h).ok()?))
            .ok_or("copy_failed")?;
        let mut bgra = vec![0u8; total];
        converter
            .CopyPixels(std::ptr::null(), stride, &mut bgra)
            .map_err(|_| "copy_failed")?;
        dib_from_bgra(w, h, &bgra).ok_or_else(|| "copy_failed".into())
    }
}

fn write_dib_to_clipboard(bytes: &[u8]) -> Result<(), String> {
    // SAFETY: allocate and populate before opening. A message-only owner avoids
    // focus changes. The clipboard owns the movable block only after success.
    unsafe {
        let owner = CreateWindowExW(
            WINDOW_EX_STYLE::default(),
            w!("STATIC"),
            None,
            WINDOW_STYLE::default(),
            0,
            0,
            0,
            0,
            Some(HWND_MESSAGE),
            None,
            None,
            None,
        )
        .map_err(|_| "copy_failed")?;
        let result = (|| {
            let mem = GlobalAlloc(GMEM_MOVEABLE, bytes.len()).ok()?;
            let ptr = GlobalLock(mem);
            if !ptr.is_null() {
                std::ptr::copy_nonoverlapping(bytes.as_ptr(), ptr.cast(), bytes.len());
                let _ = GlobalUnlock(mem);
                if OpenClipboard(Some(owner)).is_ok() {
                    let ok = EmptyClipboard().is_ok() && SetClipboardData(CF_DIB.0 as u32, Some(HANDLE(mem.0))).is_ok();
                    let _ = CloseClipboard();
                    if ok {
                        return Some(());
                    }
                }
            }
            let _ = GlobalFree(Some(mem));
            None
        })();
        let _ = DestroyWindow(owner);
        result.ok_or_else(|| "copy_failed".into())
    }
}

pub(super) fn copy(src: &Bgra, area: [u32; 4]) -> Result<(), String> {
    let bytes = dib(src, area).ok_or("bad_command: invalid crop")?;
    write_dib_to_clipboard(&bytes)
}

pub(super) fn copy_png_base64(png_b64: &str) -> Result<(), String> {
    let png = decode_base64(png_b64)?;
    let bytes = decode_png_to_dib(&png)?;
    write_dib_to_clipboard(&bytes)
}

#[test]
fn clipboard_is_a_bounded_top_down_crop() {
    let image = Bgra {
        width: 3,
        height: 2,
        data: (0..24).collect(),
    };
    let bytes = dib(&image, [1, 0, 2, 2]).unwrap();
    assert_eq!(&bytes[8..12], &(-2i32).to_le_bytes());
    assert_eq!(
        &bytes[40..],
        &[4, 5, 6, 7, 8, 9, 10, 11, 16, 17, 18, 19, 20, 21, 22, 23]
    );
    for r in [[0, 0, 0, 1], [2, 1, 2, 1], [u32::MAX, 0, 1, 1]] {
        assert!(dib(&image, r).is_none());
    }
}

#[test]
fn base64_and_wic_png_decode_into_top_down_dib_and_reject_corrupt_inputs() {
    use windows::Win32::System::Com::{COINIT_MULTITHREADED, CoInitializeEx};
    unsafe {
        let _ = CoInitializeEx(None, COINIT_MULTITHREADED);
    }
    // 1x1 solid red (RGB 255, 0, 0) PNG.
    let one_px_red_png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC";
    let png = decode_base64(one_px_red_png).unwrap();
    let dib = decode_png_to_dib(&png).unwrap();
    assert_eq!(dib.len(), 44);
    assert_eq!(&dib[4..8], &1i32.to_le_bytes());
    assert_eq!(&dib[8..12], &(-1i32).to_le_bytes());
    // BGRA byte order for solid red: B=0, G=0, R=255, A=255.
    assert_eq!(&dib[40..44], &[0, 0, 255, 255]);

    assert_eq!(decode_base64("").unwrap_err(), "copy_failed");
    assert_eq!(decode_base64("abc").unwrap_err(), "copy_failed");
    assert_eq!(decode_png_to_dib(b"not a png").unwrap_err(), "copy_failed");
}
