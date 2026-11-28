# Slipstream

Slipstream is a local download manager for macOS and Windows. It has a download toolbar, category and queue views, a sortable file list, and a transfer inspector.

## Run

Install Python 3.10 or later.

- **macOS** — double-click `Launch Slipstream.command` or run `python3 -m slipstream` from this folder.
- **Windows** — double-click `Launch Slipstream.cmd` or run `py -3 -m slipstream` from this folder.

Select **Add URL** to start a transfer. **File → Add multiple URLs** accepts one URL per line, and **File → Download all links** finds links on an HTML page. You can also drop links onto the window. Select a row for download status, speed limits, and completion actions. **Delete** and **Clear completed** leave published files on disk. **Cancel** discards a transfer and its partial data.

The launcher process keeps running after you close the browser tab. Reopen the link printed by the launcher to return to the list. Use **Ctrl+C** in the launcher terminal to stop Slipstream.

## Queues and website downloads

- **Scheduler** creates named queues with start and stop times, optional repetition, and a completion action. Turn on **Synchronize completed downloads** to check completed entries again on subsequent runs. A source update replaces a file in place while the original managed copy is unchanged.
- **Grabber** finds assets by extension and follows same-site HTML links up to the configured depth. Turn on **Save pages for offline browsing** to save linked pages and rewrite references to captured assets. Use start, stop, and repeat settings to synchronize a project. JavaScript-rendered pages can expose their links through the browser extension.
- **Options** sets the save folder, parallelism, transfer limits, categories, proxy, scanner, disconnect command, and update feed. Scanner and disconnect commands use JSON argument arrays. The scanner receives the staged file path at `{file}`, or as its final argument. It must return zero for Slipstream to publish the file. Shutdown requires the launcher account to have the operating system’s shutdown privileges.
- **View → Customize interface** sets the theme, language, toolbar style, and the order and visibility of toolbar buttons and columns. Layouts can be imported and exported as JSON. The interface offers English, Spanish, French, and Simplified Chinese.

## Browser integration and transfer formats

On macOS, use **Help → Browser setup** to prepare an extension. Chrome, Edge, Chromium, and Opera use an unpacked extension. Firefox uses a temporary add-on. Keep Slipstream running while sending links.

For **Safari 17 or later**, install Apple’s Command Line Tools with `xcode-select --install`, then select **Safari** in Browser setup. In Safari Settings, enable web developer features in **Advanced**, allow unsigned extensions in **Developer**, and enable Slipstream in **Extensions**. Grant access to the sites you want to use with Slipstream. Safari resets the unsigned-extension setting when it quits. Use **Download with Slipstream** from a link’s context menu or turn on **Handle download links** in the extension popup for links with a download attribute and common archive or installer extensions. Hold Option to let Safari handle a link. If a handoff fails, Safari handles the original link.

The extension provides context menu actions for links and groups of links, detects downloadable media, and offers optional automatic handoff. You can opt into sending matching cookies for signed-in downloads. Slipstream keeps browser cookies and manually entered passwords in memory for the transfer session. Other applications can send URLs explicitly with `python3 -m slipstream --add URL` on macOS or `py -3 -m slipstream --add URL` on Windows. Chromium supports dragging a completed file out of the list. Other browsers can use **Show in folder**.

On **macOS and Windows**, set **Options → Download capture → Watch folder** to the folder your apps save downloads to. Slipstream adds newly completed files with download-origin metadata to its list and opens them from their original location. On Windows this uses the file’s NTFS `Zone.Identifier` stream. On macOS it uses the file’s Where From metadata. Running transfers in other apps continue there.

- HTTP and HTTPS use adaptive byte-range segmentation when the server provides usable ranges and a strong validator. Those transfers can resume from saved bytes after interruption. Other transfers restart from the beginning. Slipstream reuses eligible HTTP/1.1 connections for range requests and subsequent transfers to the same origin.
- FTP, FTPS, SOCKS proxies, NTLM, and Negotiate/Kerberos use a compatible `curl` on PATH. Kerberos uses the current system credentials. Basic authentication and HTTP proxies work with the built-in HTTP transport.
- MMS and supported unprotected media streams use `ffmpeg` on PATH. Media output is saved as Matroska. Live HLS/DASH availability depends on the stream and FFmpeg build.
- **Check for updates** reads a configured HTTPS feed with a version, release URL, and notes. Slipstream checks the feed weekly while running and opens the release page for installation.

The download folder must support hard links for collision-safe publishing. Standard APFS and NTFS folders do.

## Tests

Run `python3 -m unittest discover -s tests -v` on macOS or `py -3 -m unittest discover -s tests -v` on Windows. The tests use loopback servers and temporary folders.
