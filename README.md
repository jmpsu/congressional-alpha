# Congressional Data Alpha

ETL pipeline for U.S. Congressional voting records and legislative data.

## Architecture

```
ProPublica API → Transform → S3 Lake → Cloudflare Edge Cache
                    ↓
              Query Layer (CLI / API)
```

## Data Sources

- ProPublica Congress API (voting records, members, committees)
- House/Senate clerk (bill text)
- OpenStates (state legislatures)

## Usage

```bash
npm install
npm run fetch:bills        # Download recent bills
npm run analyze:voting     # Generate voting patterns
npm run export:json        # Export to S3
```

See docs/QUERIES.md for analysis examples.
