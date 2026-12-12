# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub: open the repository's **Security** tab and choose **Report a vulnerability**. Don't open a public issue.

Include what you found, how to reproduce it, and the impact you expect. You'll get an answer as soon as possible; please give us a reasonable time to fix the problem before you disclose it.

## Supported versions

Only the latest release and `master` get security fixes.

## In scope

Chain of Command passes untrusted text (documents, web pages, other agents' messages, caller answers) to language models. Reports about these are especially welcome:

- text that escapes its `<data>` block or makes an agent follow instructions found in a document;
- a claim that passes review without the quote really appearing in its source;
- one caller seeing or changing another caller's runs or task handles;
- secrets, such as API keys, leaking into results, traces or logs.

See "Security notes" in the [README](README.md) for the design.
