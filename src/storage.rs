use crate::error::{Error, Result};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::path::Path;

#[cfg(windows)]
fn protect(data: &[u8], decrypt: bool) -> Result<Vec<u8>> {
    use windows_sys::Win32::{
        Foundation::LocalFree,
        Security::Cryptography::{
            CRYPT_INTEGER_BLOB, CRYPTPROTECT_UI_FORBIDDEN, CryptProtectData, CryptUnprotectData,
        },
    };
    let input = CRYPT_INTEGER_BLOB {
        cbData: data.len() as u32,
        pbData: data.as_ptr() as *mut u8,
    };
    let mut output = CRYPT_INTEGER_BLOB {
        cbData: 0,
        pbData: std::ptr::null_mut(),
    };
    unsafe {
        let ok = if decrypt {
            CryptUnprotectData(
                &input,
                std::ptr::null_mut(),
                std::ptr::null(),
                std::ptr::null_mut(),
                std::ptr::null(),
                CRYPTPROTECT_UI_FORBIDDEN,
                &mut output,
            )
        } else {
            CryptProtectData(
                &input,
                std::ptr::null(),
                std::ptr::null(),
                std::ptr::null_mut(),
                std::ptr::null(),
                CRYPTPROTECT_UI_FORBIDDEN,
                &mut output,
            )
        };
        if ok == 0 {
            return Err(Error::new(
                500,
                "credential_store_error",
                "Windows credential protection failed",
            ));
        }
        let result = std::slice::from_raw_parts(output.pbData, output.cbData as usize).to_vec();
        LocalFree(output.pbData as *mut _);
        Ok(result)
    }
}
pub fn save(path: &Path, value: &Value) -> Result<()> {
    let raw = serde_json::to_vec(value)?;
    #[cfg(windows)]
    let (kind, data) = ("dpapi", protect(&raw, false)?);
    #[cfg(not(windows))]
    let (kind, data) = ("file", raw);
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let tmp = path.with_extension(format!("{}.tmp", uuid::Uuid::new_v4().simple()));
    let result = (|| -> Result<()> {
        use std::io::Write;
        let mut options = std::fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let mut f = options.open(&tmp)?;
        f.write_all(&serde_json::to_vec(
            &json!({"storage":kind,"data":STANDARD.encode(data)}),
        )?)?;
        f.sync_all()?;
        drop(f);
        std::fs::rename(&tmp, path)?;
        Ok(())
    })();
    let _ = std::fs::remove_file(tmp);
    result
}
pub fn load(path: &Path) -> Result<Value> {
    let result = (|| -> Result<Value> {
        let envelope: Value = serde_json::from_slice(&std::fs::read(path)?)?;
        let data = STANDARD
            .decode(envelope["data"].as_str().unwrap_or(""))
            .map_err(|_| Error::bad("Invalid session"))?;
        let data = match envelope["storage"].as_str() {
            Some("file") => data,
            Some("dpapi") => {
                #[cfg(windows)]
                {
                    protect(&data, true)?
                }
                #[cfg(not(windows))]
                {
                    return Err(Error::bad("Windows session cannot be loaded here"));
                }
            }
            _ => return Err(Error::bad("Unknown session storage")),
        };
        Ok(serde_json::from_slice(&data)?)
    })();
    result.map_err(|_| {
        Error::new(
            503,
            "login_required",
            "Cannot load saved session; run codeagent-gateway login",
        )
    })
}
