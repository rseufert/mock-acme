# Security

## What this is, which decides what counts

`mock-acme` is a **reference**: worked integrations between the mocks, each with
tests that run against them. It is not a client library to put in front of real
money, and it is not hardened for that. It is a client and serves nothing: it
listens on no port.

This file says plainly what is a vulnerability in such a thing and what is not.

## In scope

Something that could harm the machine it runs on or the project that installed
it, when it is run as intended, against the mocks:

- an answer from a mock, or a document one of them hands over, that gets it to
  run code, or to read or write a file other than the ledger or register it was
  given the path of
- sending anything to a host other than the URLs it was given
- anything wrong with the published artifact: the sdist or wheel on PyPI
  containing something the tagged source does not, or the release workflow being
  divertible into publishing from somewhere other than a `v*` tag of this
  repository

The last one is the one we would most want to hear about. There is no stored
PyPI token to revoke - publishing is Trusted Publishing over OIDC - and PyPI
refuses a re-upload of a version it already has, so a bad artifact cannot be
replaced, only yanked.

## Not in scope

These are known; a report about one of them will be closed with a pointer here:

- no authentication and no TLS towards the mocks, which ask for neither
- a ledger or register kept as plain JSON
- a mock, or anybody who can answer in its place, telling it something untrue:
  it believes the systems it talks to
- an invoice paid twice, lost or cleared wrongly. That is a bug, and the most
  valuable kind this project can be told about, but the money is invented: open
  an issue in the tracker

If you have copied a module into something that moves real money, what it does
there is yours to check. Say so in an issue if you find it wrong, because the
copy here is wrong too.

## Reporting

Use GitHub's private vulnerability reporting: the **Security** tab of this
repository, then **Report a vulnerability**. That keeps the report private until
there is something to say about it, and it does not require you to find an email
address.

Please do not open a public issue for anything in the "in scope" list.

Expect a first reply within a week. This is a small project maintained in
spare time; there is no on-call rotation and no paid support.

## Which versions get fixed

The latest release, and nothing else. There are no maintenance branches and no
backports: while the major version is `0`, the fix goes into the next release
from `main`. If you are pinned to an older version, the upgrade is the fix.
