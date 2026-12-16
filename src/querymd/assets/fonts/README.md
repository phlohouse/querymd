# Report fonts and colours

The report uses typefaces selected from https://design.interfere.com/fonts/.

- Inter Variable 4.1: https://github.com/rsms/inter/tree/v4.1/docs/font-files
- OpenMono 1.001 Regular: https://github.com/anomalyco/openmono/tree/6a91729ee0fcdd22894bac658db77145cf128401/fonts/OpenMono/woff2,
  subset to Latin, punctuation and arrows (about 40 KB) with
  `pyftsubset OpenMono-Regular.woff2 --unicodes="U+0000-00FF,U+0131,U+0152-0153,U+02C6,U+02DA,U+02DC,U+2000-206F,U+2190-21FF,U+2212,U+2215,U+20AC,U+2122,U+2260,U+2264,U+2265" --layout-features='*' --flavor=woff2`

Both fonts include their SIL Open Font License text. Reports do not embed the licenses. WOFF2 files supply offline browser
fonts. The Inter TTF supplies the same typeface to the static chart renderer.

The categorical palette uses blue, orange, green, ochre, pink, cyan, violet, and grey
selected from https://design.interfere.com/colors/.
Series colours stay the same in light and dark modes. Chart surfaces, labels, and grids
adapt to the system colour scheme. Report text and links use neutral and blue colours.
