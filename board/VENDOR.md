# Vendored files

## chart.umd.js

- Library: Chart.js 4.5.1, MIT license, release notes at https://github.com/chartjs/Chart.js/releases/tag/v4.5.1
- Source: https://cdn.jsdelivr.net/npm/chart.js@4.5.1/dist/chart.umd.js
- SHA-256: `ecc3cd1eeb8c34d2178e3f59fd63ec5a3d84358c11730af0b9958dc886d7652a`
- Size: 208518 bytes

To update the file:

- Download the new version from the same URL with the new version number.
- Run `sha256sum board/chart.umd.js` and write the new hash in this file.
- Write the new version, URL, and size in this file.

## fonts/ibm-plex-sans-latin.woff2

- Font: IBM Plex Sans variable Latin subset, SIL Open Font License 1.1 (`board/fonts/LICENSE-ibm-plex-sans.txt`)
- Source: https://github.com/rapira-rs/rapira-rs.github.io/blob/main/static/fonts/ibm-plex-sans-latin.woff2
- SHA-256: `e2291e842cf5af167122a22881a740c7f2dda7716f1e8cd76680264f4a859470`
- Size: 45712 bytes

## fonts/openmono-regular-latin.woff2

- Font: OpenMono Regular Latin subset, SIL Open Font License 1.1 (`board/fonts/LICENSE-openmono.txt`)
- Source: https://github.com/rapira-rs/rapira-rs.github.io/blob/main/static/fonts/openmono-regular-latin.woff2
- SHA-256: `4bdfc585f7f5dd02e555aaf5c6402e5abb277ac17f8169ac5fb7347c242700fc`
- Size: 103596 bytes

## fonts/openmono-semibold-latin.woff2

- Font: OpenMono SemiBold Latin subset, SIL Open Font License 1.1 (`board/fonts/LICENSE-openmono.txt`)
- Source: https://github.com/rapira-rs/rapira-rs.github.io/blob/main/static/fonts/openmono-semibold-latin.woff2
- SHA-256: `788bf452701f07d9416dd43db872046b4c7ca229a95aba4a7281eb4d75f91568`
- Size: 104168 bytes

To update the fonts:

- Copy the `.woff2` and `LICENSE-*.txt` files from `rapira-rs/rapira-rs.github.io` `static/fonts/` into `board/fonts/`.
- Run `sha256sum board/fonts/*.woff2` and `stat -c '%s %n' board/fonts/*.woff2` and write the new hashes and sizes in this file.
