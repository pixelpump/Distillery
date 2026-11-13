use std::env;
use std::sync::Mutex;
use tauri::Manager;
use tauri::menu::{MenuBuilder, MenuItemBuilder};
use tauri::tray::TrayIconBuilder;
use tauri_plugin_shell::ShellExt;
use tauri_plugin_shell::process::CommandEvent;

struct SidecarChild(Mutex<Option<tauri_plugin_shell::process::CommandChild>>);

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .setup(|app| {
            #[cfg(target_os = "macos")]
            app.set_activation_policy(tauri::ActivationPolicy::Accessory);

            let handle = app.handle().clone();

            let sidecar_command = handle
                .shell()
                .sidecar("distillery-server")
                .expect("failed to create sidecar command")
                .args(["--host", "127.0.0.1", "--port", "8000"]);

            let (mut rx, child) = sidecar_command
                .spawn()
                .expect("failed to spawn sidecar");

            app.manage(SidecarChild(Mutex::new(Some(child))));

            tauri::async_runtime::spawn(async move {
                while let Some(event) = rx.recv().await {
                    match event {
                        CommandEvent::Stdout(line) => {
                            println!("[sidecar] {}", String::from_utf8_lossy(&line));
                        }
                        CommandEvent::Stderr(line) => {
                            eprintln!("[sidecar] {}", String::from_utf8_lossy(&line));
                        }
                        CommandEvent::Terminated(status) => {
                            eprintln!("[sidecar] terminated: {:?}", status);
                            break;
                        }
                        _ => {}
                    }
                }
            });

            let open_item = MenuItemBuilder::with_id("open", "Open Distillery")
                .build(app)?;
            let status_item = MenuItemBuilder::with_id("status", "Server Status: Running on 127.0.0.1:8000")
                .enabled(false)
                .build(app)?;
            let ext_item = MenuItemBuilder::with_id("extension", "Install Browser Extension")
                .build(app)?;
            let logs_item = MenuItemBuilder::with_id("logs", "View Logs")
                .build(app)?;
            let about_item = MenuItemBuilder::with_id("about", "About Distillery")
                .build(app)?;

            let menu = MenuBuilder::new(app)
                .item(&open_item)
                .separator()
                .item(&status_item)
                .separator()
                .item(&ext_item)
                .separator()
                .item(&logs_item)
                .separator()
                .item(&about_item)
                .separator()
                .quit()
                .build()?;

            let _tray = TrayIconBuilder::new()
                .icon(app.default_window_icon().unwrap().clone())
                .menu(&menu)
                .on_menu_event(|_app, event| {
                    match event.id().as_ref() {
                        "open" => {
                            let _ = opener::open("http://localhost:8000");
                        }
                        "extension" => {
                            let path = env::current_exe()
                                .ok()
                                .and_then(|p| {
                                    p.parent().map(|parent| {
                                        parent.join("../../../Resources/extension")
                                    })
                                })
                                .filter(|p| p.exists())
                                .unwrap_or_else(|| {
                                    env::current_dir().unwrap_or_default()
                                });
                            let _ = opener::open(&path);
                        }
                        "logs" => {
                            let home = env::var("HOME").unwrap_or_default();
                            let _ = opener::open(format!(
                                "{}/Library/Logs/Distillery/distillery.log",
                                home
                            ));
                        }
                        "about" => {
                            let _ = std::process::Command::new("osascript")
                                .args([
                                    "-e",
                                    "display notification \"A clean reading companion — extract, summarize, and listen to articles.\" with title \"Distillery\" subtitle \"Version 1.0.0\"",
                                ])
                                .spawn();
                        }
                        _ => {}
                    }
                })
                .build(app)?;

            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error building tauri application");

    let handle = app.handle().clone();

    app.run(move |_h, event| {
        if let tauri::RunEvent::Exit = event {
            if let Some(state) = handle.try_state::<SidecarChild>() {
                if let Ok(mut guard) = state.0.lock() {
                    if let Some(child) = guard.take() {
                        let _ = child.kill();
                    }
                }
            }
        }
    });
}
