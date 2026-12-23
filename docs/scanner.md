# Halal Ingredient Scanner

The shopper-facing side of this database. Scan a barcode or paste an ingredient list, and it shows which ingredients matter and why.

**[Try it live → afiaon.com/halal-scanner](https://afiaon.com/halal-scanner/)**

| Paste a label | See what was flagged, and why |
|---|---|
| ![Ingredient list typed into the scanner](scanner-check.webp) | ![Result: pork gelatin not permitted, natural flavors source not stated, carmine scholars differ](scanner-result.webp) |

Captured from the live site on December 22, 2026, with a made-up ingredient list.

## How it works

```mermaid
flowchart TD
    U[Barcode or<br/>ingredient list] --> F{Ingredients<br/>on file?}
    F -->|AFIA database| C[Compare with<br/>AFIA ingredient rules]
    F -->|USDA or<br/>Open Food Facts| C
    F -->|entered by shopper| C
    C --> R[Result with a reason<br/>for each flag]
```

## Design choices

- **Three kinds of flag, kept apart:** not permitted, source not stated, and scholars differ. "The label does not say" is an answer of its own, never rounded up to safe or down to forbidden.
- **Every flag has a reason** in one plain sentence.
- **It shows where the answer came from,** when it was recorded, and whether a person has reviewed it.
- **An ingredient check, not a certification.** The result says so. Only products with a certificate on file are marked Halal certified.

The scanner is a WordPress plugin inside the store. Its source is private; this repo holds the research pipeline behind it.
