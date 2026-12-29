# 1Password Icon Refresh

Finds good icons for your 1Password logins and shows them on a page on your own computer, so you can replace missing or outdated ones. Works for public websites and for local devices and apps.

Independent project, not affiliated with or endorsed by 1Password.

> **You set the icons by hand.** The 1Password CLI and SDKs have no way to change an item's icon (checked December 2026, CLI reference and Python SDK 0.5.0). Bulk editing is an [open feature request](https://www.1password.community/1password-at-work-58/feature-request-bulk-edit-of-item-icons-22442).

## A word about privacy and why this tool

1Password can fetch icons for your logins automatically. It calls them "rich icons". They are convenient, but they reveal something about you. According to 1Password's article [About rich icons and your privacy](https://support.1password.com/rich-icons-privacy/?linux):

- **Requests show which sites you use.** The icon server receives your IP address, the domain of the login and the user agent. 1Password says it cannot control what the server's provider does with this data.
- **Downloaded icons are not encrypted.** Someone who watches your internet traffic, or has access to your device or its backup, may be able to tell from the file names which websites you have saved.
- **Icons you add yourself are encrypted** together with their item.

So the private choice is to use your own icons and turn rich icons off, but finding hundreds of icons by hand is tedious. This tool does the searching: it runs on your computer and gets the icons straight from the sites you have logins for, which you visit anyway. No icon server sees your list. It also covers local devices and apps, and sites whose rich icon is missing or outdated.

**Turn off rich icons** once you have set your own. On Linux, select your account at the top of the 1Password sidebar, then **Settings > Privacy**, and turn off **Show app and website icons**. The browser extension has its own switch under **Settings > Appearance & shortcuts**. Logins without an icon of your own then get a generic one.

What the tool itself reads, saves and contacts is listed under [Privacy](#privacy).

## Setup (Linux)

You need Python 3.10 or later with Pillow, `rsvg-convert`, the 1Password desktop app and its CLI.

1. Install the packages. On Arch or CachyOS (the CLI is in the AUR):

   ```bash
   sudo pacman -S --needed python-pillow librsvg
   paru -S 1password-cli
   ```

   For other systems, see [Get started with 1Password CLI](https://www.1password.dev/cli/get-started).
2. In the 1Password app, open **Settings > Security** and turn on **Unlock using system authentication**. This needs PolKit and a running PolKit agent, which shows the prompt.
3. Open **Settings > Developer** and turn on **Integrate with 1Password CLI**.
4. Check the connection. 1Password asks you to approve it, then your vaults are listed:

   ```bash
   op vault list
   ```

With more than one account, set `OP_ACCOUNT` to the sign-in address of the one to use.

## Use

```bash
python3 op_icons.py export
python3 op_icons.py find
```

`export` takes `--vault NAME` to limit it to one vault. `find --missing` searches only the sites that have no good icon so far, and never replaces an icon with a smaller one.

Then open `output/review.html`:

![The review page: each login with up to three icons, its result, and buttons to copy the title, copy the icon's path or download it](docs/review-page.png)

*Sample logins. The page shows your own.*

For each login:

1. Select **Copy title** and search for it in 1Password.
2. On the page, pick one of up to three icons. The first one is preselected.
3. Set it in 1Password in one of the ways below.
4. Tick **Done**. The ticks are kept in that browser.

### Ways to set an icon

In the 1Password app, open the login and select **Edit**, then the arrow on its icon, then **Choose New Icon**. A file dialog opens. Afterwards select **Save**. ([1Password's instructions](https://1password.com/blog/personalize-1password-custom-icons))

| Way | Good for | How |
|---|---|---|
| **Copy path** | Most logins, saves downloading anything | In the file dialog press `Ctrl+L`, then `Ctrl+V`, then `Enter`, and open the file. Works in [Luciole](https://github.com/noctalia-dev/luciole) and should work in GTK dialogs. Without `Ctrl+L` first, Luciole says "Not available while choosing files". |
| **Download** | Dialogs without a path field | Save the icon in `output/icons_selected/`, keep the file name, and pick it in the file dialog. |
| **Your own image** | No icon, or only a small or wrong one | Save a logo from the company's website or app, best as a square PNG of 180 px or more, and pick it in the file dialog. |

What does not work:

- **Drag and drop or paste:** 1Password 8 [does not accept them for icons](https://www.1password.community/1password-at-home-31/please-restore-the-ability-to-paste-or-drag-and-drop-a-new-item-icon-19071).
- **By script:** the 1Password CLI and SDKs cannot change icons.

### Mark downloaded icons as done

Logins whose icon is in `output/icons_selected/` can be marked as done for you. An image of your own counts too if it is named after the site, such as `example.com.png`. Rebuild the page, then reload it in the browser. This takes a moment and contacts no site:

```bash
python3 op_icons.py page
```

- If several logins share a site, they show "downloaded" but are not marked as done, because each one has to be set in 1Password.
- If you untick a login, it stays unticked.
- To use another folder, add `--selected FOLDER`. `find` checks the folder too.

### Results

`output/icons.json` holds the same list as data: ID, title, vault, site, whether it is done, and the file, source and size of each icon.

| Result | Meaning |
|---|---|
| Good | 128 px or more |
| Please check | 64 to 127 px, a recognised app's logo, taken from another saved address or a parent domain, after a redirect, or hard to see in dark or light mode |
| Low resolution | Under 64 px |
| No icon | None found. The page says why. |

This rates the size, not whether it is the right logo.

## How icons are found

1. **Named by the page:** icon links, Apple touch icons and the web app manifest.
2. **Standard locations:** `/apple-touch-icon.png`, `/favicon.svg` and `/favicon.ico`.
3. **Web root:** if nothing of 128 px or more turned up, other common names (about 20 for local devices; 6 for public sites, and only if the page names no icon), such as `/manifest.json`, `/logo.svg`, `/logo192.png` and `/android-chrome-512x512.png`.
4. **Parent domain:** for public sites with nothing usable, `example.com` for `login.example.com`.

5. **Other saved addresses:** if a login has more than one website and the main one gives nothing of 128 px or more, the others are searched too. The main site wins unless another has a larger icon. Shared sign-in services, such as Okta, are skipped because they show their own logo.
6. **App logo:** for local devices and apps still without an icon of 128 px or more, the logo of the app they appear to be. See below.

Every file must be a real, roughly square image that is not one flat colour. Many apps answer every address with their web page, so "200 OK" proves nothing. SVGs are converted to PNG, and larger icons are reduced to 256 px.

### Local devices and apps

- Run it on a computer that can reach them, with the device switched on.
- Self-signed certificates are accepted for private addresses.
- Icons are also read from login pages that answer with an error such as 401.
- If the saved address has a folder, such as `http://192.168.1.2/admin`, that folder is searched before the web root. So several apps on one host can have their own icons.
- The tool never signs in. If a device serves icons only after login, it can often still be recognised.

**Recognising the app:** the tool compares names from the login prompt, page title, address and login title, in that order, with the list of [Dashboard Icons](https://github.com/homarr-labs/dashboard-icons), a collection of logos for self-hosted apps. A page titled "Brother DCP-L3560CDW series" gets the Brother logo, for example. This also works for `.local` devices that are switched off, if their name or login title gives them away.

It is a guess, so the page says what it was based on. If the device has a usable icon of its own (64 px or more), that stays first. Turn this off with `find --no-app-logos`.

## Privacy

- `op item list` can include user names. Only the ID, title, vault name and site address are saved. The rest is dropped in memory, and passwords are never requested.
- Of each address, only the scheme, host and port are kept. For private addresses a short folder is kept too, unless it looks like an ID.
- Icons come straight from the sites you have logins for, which you visit anyway. No icon server in between sees the list. The review page loads nothing from the internet.
- One outside source is used, for local logins only: GitHub, which hosts Dashboard Icons. The list of app names is downloaded and compared on your computer, then only the matching logos are fetched. GitHub sees your IP address and those app names, not your addresses or login titles. `--no-app-logos` avoids it.
- A public site cannot send the tool to a private address. Each name is looked up once per run, so the address that was checked is the one that is used.
- `logins.json` and `output/` show where you have accounts. Only your user can read them, and Git ignores them. Delete them when you are done. This includes your saved icons:

  ```bash
  rm -r logins.json output
  ```

## Limits

- A search of about 300 logins takes two to three minutes. Names are looked up at five per second at most, because Pi-hole by default blocks a computer that sends more than 1000 queries a minute.
- Sites on the same network are searched one after another, with pauses. Shopify, for example, limits requests to all its shops together, then answers "too many requests" (429) for several minutes. If that happens, wait ten minutes and run `find --missing`.
- If many addresses cannot be looked up, the search stops and keeps the previous results.
- The CLI does not say which icon 1Password shows now, so every login is listed.
- Sites that block scripts may give a small icon or none.

## Tests

```bash
python3 -m unittest
```

They use a local test server and need no internet or 1Password.

## Licence

[MIT](LICENSE)
