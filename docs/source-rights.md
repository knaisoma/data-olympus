# Check source rights before importing drafts

Use `data-olympus import --source-policy FILE` when a team needs a record of
which local documents it reviewed for import. The person responsible for
the source records its origin, declared owner, evidence reference and
decision in a separate JSON file. Keep that file under reviewer control,
outside the input directory. Never accept a policy supplied by the source.

The check runs offline. It records an operator's declaration. It cannot
establish ownership or grant a license. Someone who can edit the policy or
omit the flag can bypass the check. For a required workflow, have a trusted
runner supply the policy and control who can publish the resulting drafts.

## Try it with your own example

In a new directory, create a sample rule and calculate its SHA-256 digest.

```bash
printf '# Review\n\nAsk another maintainer to review the change and record their decision before publishing the next build.\n' > AGENTS.md
python -c 'from pathlib import Path; import hashlib; print(hashlib.sha256(Path("AGENTS.md").read_bytes()).hexdigest())'
```

Save this as `policy.json`, replacing the digest placeholder with the output.
Use `allow` only after a reviewer has checked the source and recorded the
basis for the decision. For real data, use the reference to that record.

```json
{
  "version": 1,
  "kind": "agents-md",
  "purpose": "import",
  "entries": [
    {
      "path": "AGENTS.md",
      "sha256": "REPLACE_WITH_64_LOWERCASE_HEX_DIGITS",
      "declared_source": "Team handbook",
      "declared_owner": "Example team",
      "evidence_id": "review-42",
      "decision": "allow"
    }
  ]
}
```

```bash
data-olympus import AGENTS.md --kind agents-md --tier T3 \
  --source-policy policy.json --out drafts --json
```

The example writes drafts to a new directory. Edit the input and repeat with
`--out changed`. The new bytes have no matching decision, so the command exits
with code 3 and leaves `changed` absent. Review the change before issuing new evidence.

## What the importer checks

- The policy applies only to the named [import kind](adoption.md#3-migrating-an-existing-rule-corpus)
  and the purpose `import`. It has no effect on retrieval, training, editing,
  Git operations or the MCP write tools. Omitting the flag keeps the normal
  import behavior and report format.
- Use the exact filename for a single file or a relative path with forward
  slashes for a directory. The regular ADR and OKF discovery rules select
  the files. A policy cannot add files to the import. Each selected file needs
  a matching path and digest. Line endings and byte order marks affect the
  digest. The importer parses the checked snapshot even if the source changes.
- Every field in the example is required. Paths, digests and evidence IDs must
  each be unique. For identical files, run separate reviews and imports.
  Use an opaque ID up to 128 characters long starting with a letter or digit.
  The remaining characters can be ASCII letters, digits, dots, underscores,
  colons or hyphens. Keep private details out of filenames and IDs.
- Use regular UTF-8 files, paths without symlinks or `..`, and a fresh output
  directory. Protected imports reject `--force`. The policy limit is 1 MiB
  and selected inputs together may occupy up to 64 MiB. The host must support
  opening files relative to directory handles without following symlinks.

## Read the result

| Exit | Result |
| --- | --- |
| 0 | All inputs allowed. The drafts passed lint. |
| 1 | Check the diagnostic. Output lint errors leave drafts for review. |
| 2 | Invalid input, policy or destination. Correct the error before retrying. |
| 3 | At least one file needs review, was denied or lacks matching evidence. No drafts written. |

Only `allow` passes. Use `review` to request a decision or `deny` to refuse
the import. The importer reports `unknown` when evidence is missing or stale.
A held import returns `created: []` and `source_rights` with `--json`.
On success, the JSON report and the output directory's
`.data-olympus-import` marker contain the same receipt. It lists the policy
digest, time, tool version, purpose, input names, hashes, decisions and
evidence references. The declared owner and origin stay in the policy.
Store the policy and report together in your review system if you need
history. The marker is local, mutable and separate from the server audit log.
