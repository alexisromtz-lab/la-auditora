---
title: "How I found 6 silent security gates in GnuTLS (and why CI green isn't always what it seems)"
published: false
description: "There is a dangerous assumption in modern software engineering: \"The pipeline is green, therefore the code is safe.\" In GnuTLS, six test jobs cannot turn it red."
tags: devops, gitlab, security, opensource
canonical_url: "https://alexisromtz-lab.github.io/la-auditora/portafolio/articulos/en/how-i-found-6-silent-security-gates-in-gnutls-and-why-ci-green-isnt-always-what-it-seems-145d/"
---

There is a dangerous assumption in modern software engineering: **"The pipeline is green, therefore the code is safe."**

But what if the pipeline is lying to you? 

I recently ran a static analysis on the GitLab CI configuration of **GnuTLS**, a foundational cryptographic library that secures a massive portion of the internet's TLS traffic. 

I found **six test jobs that can fail without turning the pipeline red**. 

Out of 15 jobs in the file that execute a test runner, 6 of them (40%) are configured with `allow_failure: true`. This means that if a test fails, GitLab still reports the pipeline as passed. 

Here is the breakdown of what I found, why it matters, and how it can be fixed in one line.

### The 6 Silent Gates

| Job | `allow_failure` at | What it runs |
|---|---|---|
| `mingw64/test` | `.gitlab-ci.yml:127` | `mingw64-make -C tests check` under wine |
| `mingw32/test` | `.gitlab-ci.yml:127` | same, 32-bit |
| `fedora-threadsan/test` | `.gitlab-ci.yml:480` | ThreadSanitizer suite |
| `fedora-cross/aarch64-linux-gnu/test` | `.gitlab-ci.yml:614` | full suite under qemu |
| `fedora-cross/ppc64le-linux-gnu/test` | `.gitlab-ci.yml:632` | same (big-endian) |
| `fedora-cross/s390x-linux-gnu/test` | `.gitlab-ci.yml:650` | same (big-endian) |

For contrast, there are 9 other jobs in the same file (like `fedora/test` and `fedora-sanitizers/test`) that *do* hard-fail the pipeline. So the project clearly wants strict gates; these six are the exception.

### Why is this dangerous?

Two of these jobs (`mingw*` and `fedora-threadsan`) have a comment that says: 
> `# FIXME: the above step doesn't work on a rootless container`

The intention was to forgive *one specific step* (like a container setup). But in GitLab CI, `allow_failure: true` applies to the **entire job**. If a real data-race regression or a byte-order bug is introduced, the pipeline will stay green.

Even worse, the four `fedora-cross` jobs have *no comments at all*. They carry no stated reason. The `ppc64le` and `s390x` jobs are the only ones testing big-endian architectures. A failure there could silently reach `master`.

### The Surgical Fix

You don't need to remove the escape hatch entirely. If the runner is flaky (e.g., OOM or timeout), you can tell GitLab to forgive *only* infrastructure errors, while still failing the pipeline on actual assertion errors (exit code 2).

Instead of:
```yaml
allow_failure: true
```

Do this instead:

```yaml
allow_failure:
  exit_codes: [137]
```

`137` is SIGKILL: the code you get from an OOM kill or a runner timeout. A real assertion failure from `make check` exits with `2`, and with the block above it still turns the pipeline red. You forgive the infrastructure; you do not forgive the tests. The same shape applies to the other five jobs, and to `.mingw` at line 127, which is the template behind both Windows legs.

If the project would rather not touch the YAML at all, one comment line per job saying *why* already turns a silent concession into an auditable one: the next reader can then decide whether the reason still holds.

### What this audit does not measure

An audit that does not declare its own limits is not a measurement, it is an opinion with numbers.

- **The test suite was never executed.** Nothing here says whether those six jobs pass, fail or are flaky today. What is measured is a gate that *cannot close*, not an observed failure.
- **`fedora-interop/test`** (`.gitlab-ci.yml:357`, the verb at `.gitlab-ci.yml:380`) runs interop against OpenSSL and NSS through `tmt`. `tmt` is not in the instrument's vocabulary of runners, so that job is **not measured**: it is neither counted as a gate nor reported as clean.
- **`meson test`, `ninja test` and `ctest`** are outside the vocabulary too. None of them appears in this file, and it is said here so that `6 of 15` is not read as a universal denominator.
- **The age of those six lines is unknown.** The clone is `--depth 1` and the GitLab v4 API does not expose `blame`.

### The part that matters more: my tool said zero first

The first run of the auditor over GnuTLS returned **0 gates**.

Zero is the answer you want, and that is exactly why it is the most dangerous number an instrument can give you. It was not cleanliness, it was blindness. Three defects in my own tool, all found in that same run:

1. **The autotools runner was invisible.** The regex demanded the substring "test", so `make check` — the canonical test runner of any C project — did not count as running tests.
2. **`extends:` was not resolved.** Jobs that only declare `allow_failure` and inherit `script` from a template never became units: for the engine, two Windows jobs did not exist.
3. **The locus of an inherited verb came out `None`.** Publishing `.gitlab-ci.yml:None` is publishing a row with no place. It was fixed so that the locus is the template that declares the verb (line 127), and scoped to the job block so that a verb belonging to the *next* job is not published as its own.

After the fix, `--self-test` went from 23 to 27 cases and the suite from 32 to 34 tests. **The 6 in this article is the first number my instrument was able to see. The 0 before it was not a result.**

### Reproduce it

```bash
git init -q /tmp/audit-gnutls && cd /tmp/audit-gnutls \
  && git remote add origin https://gitlab.com/gnutls/gnutls.git \
  && git fetch -q --depth 1 origin 3e3724cdb1ae4b954dfb29b689b990e23fe7bdd9 \
  && git checkout -q FETCH_HEAD
```

No tool is needed to see the finding:

```bash
grep -n 'allow_failure' .gitlab-ci.yml
```

Seven lines come back. The seventh (`.gitlab-ci.yml:467`, `fedora-threadsan/build`) is **not** a gate: its only `check` is `TESTS=""` (line 465), which walks the test tree without executing anything. Six of the fifteen jobs that invoke a test runner cannot turn the pipeline red.
