# Section-based custom artifacts to A2MDX

Migration `0431_custom_artifact_a2mdx`, following `0430_foreground_continuation`, converts current section-based
custom artifact definitions into the existing A2MDX `basic` catalog. It adds no rendering engine. The Core current
catalog, authoring and runtime content validation use A2MDX after migration. The SPA candidate deliberately reads
both contracts until installation evidence permits a separate reader-removal change.

## Required installation order

1. Ship the SPA bridge that reads old definitions and supports the new optional A2MDX properties below.
2. Inventory every intended UI reader, including embedded hosts, and verify installed support for those properties.
   An older reader may silently display whole percentages as ratios or ignore fixed decimal precision.
3. During a maintenance window, stop writes and run the Core tenant migration through the normal Alembic runner.
   This migration declares `backward_compatible=False`; automatic rolling compatibility must not be assumed.
4. Verify zero current rows with `render_spec IS NOT NULL`, review conversion revisions, and check saved artifact
   displays and selection save/reload in every intended host.
5. Remove the SPA section-based reader in a separate change after installed adoption is established.

The source change and local qualification do not authorize or perform publication, hosted migration, or deployment.
There is no verified installation inventory in the local receipt, so the physical SPA reader remains necessary.

## Conversion contract

| Existing field | Existing A2MDX component and explicit properties |
| --- | --- |
| Sections, headings, descriptions | `Column`, `Text`; contiguous metrics use `Grid columns="auto"`. |
| Nonempty text | `Text value`, `required="true"`, `preserve_whitespace="true"`. |
| Nonempty string list | `List items`, `required="true"`. |
| Number and currency | `Metric`, fixed `decimal_places="0"` through `"4"`, `locale="browser"`, original currency. |
| Percentage in 0–100 units | `Metric format="percent" percent_scale="whole" min="0" max="100"`, fixed precision. |
| ISO date | `Text format="date" date_style="short\|medium\|long"`, UTC calendar formatting. |
| Status code | `Status options` maps the original code to its exact label and tone. |
| Required selection | `Dropdown save="change" nullable="false"`, original options and helper text. |
| Optional selection | `Dropdown save="change" nullable="true"`, original null and option semantics. |
| Compact field labels | Horizontal `Field labelWidth="compact"`; narrow containers stack naturally. |

These properties extend general components and preserve their defaults when omitted. Current percentage defaults
remain ratios; current metric formatting remains unchanged unless explicit options are supplied. Metadata is emitted
as collision-free `@data` constants, preserving literal interpolation-looking text, quotes, markup and Unicode.
The original teaching body is retained whole, followed by an instruction that the catalog owns presentation.

Immediate selection saving uses the artifact parent's existing authenticated content update path. Every selection is
disabled while its save is pending, only the active selection shows loading, and failure retains the saved value and
offers a retry. Nullable controls alone offer clearing. Preview without a saved instance or save host is disabled.

## Data, history, and failure policy

The migration validates every current source/example and every matching stored instance before writing any definition.
It rejects malformed definitions, incompatible stored values, conflicting current history, conflicting renderer
configuration, an emitted source/example over 64 KiB, or a resulting teaching body over 32,000 characters. It does not
truncate, reinterpret, repair, or skip these rows. Resolve the reported source issue before retrying the transaction.

Tables are locked against concurrent writes. Keyset reads use pages of 100 and history/catalog writes use batches of
100 within one transaction. A failure rolls back the whole conversion. This is a maintenance migration: scans and
table locks scale with populated data and should be qualified against the intended tenant size before scheduling.

Each converted type gains one revision and archives its exact pre-conversion definition with the canonical SHA256.
Older history documents remain byte-identical. Instance content, state, identities, metadata and timestamps are not
rewritten. Instances resolve the current type by name; they do not pin renderer snapshots. Archived and unavailable
types are converted too. The retained database columns are fenced to SQL NULL after conversion.

Raw historical section-based documents remain visible as inert review metadata. Their restore returns 409 rather
than replacing the current renderer. Automatic downgrade refuses because it could overwrite later authored changes.
Rollback requires the normal reviewed database/application recovery plan; do not stamp or reset tenants.

## Local qualification boundary

The focused PostgreSQL scenario covers 101 definitions and 102 instances, invalid content beyond the first page,
atomic preflight, unchanged history and content bytes, fixed formatting, required/null choice validation, real content
PATCH/reload and refusal to restore the old renderer. Native Chrome qualification mounts the actual
`GenericArtifactTag`, native controls, Vuex module and API methods against mounted Core HTTP and disposable PostgreSQL.
Before/after captures cover all eight field kinds, three date styles, literal metadata, Unicode, negative zero,
pending/error/retry, nullable clearing and persisted selection reload with compact fields.

The native session used its existing en-US locale. A real `Intl.NumberFormat` component check covers German decimal
formatting; browser locale override was unavailable. This is a local component composition, not full hosted SPA
authentication, installed-host inventory, or rollout proof.
