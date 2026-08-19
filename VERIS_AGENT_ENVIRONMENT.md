<!--
Licensed to the Apache Software Foundation (ASF) under one or more contributor
license agreements. See the NOTICE file distributed with this work for
additional information regarding copyright ownership. The ASF licenses this
file to you under the Apache License, Version 2.0 (the "License"); you may not
use this file except in compliance with the License. You may obtain a copy of
the License at https://www.apache.org/licenses/LICENSE-2.0
-->

# Veris Fineract Agent Runtime

This fork pins the exact Apache Fineract and PostgreSQL images used by the
synthetic investigation benchmark. The runtime is an ephemeral evaluation
fixture, not a production deployment.

The application image reports source commit
`836495e154c960eef4f9e52a627bfebf74442d49`, which is the commit checked out by
this fork. Startup fails if the image's Actuator metadata reports another
revision. Image references are immutable SHA-256 digests.

## Start one isolated runtime

Docker Compose is optional. The standard-library lifecycle works with the
Docker CLI alone:

```bash
python3 scripts/veris-fineract-env.py up
```

It creates:

- a private Docker network;
- PostgreSQL with no host port;
- Fineract on `https://127.0.0.1:18443`; and
- a secret-free state receipt in `.veris-runtime/`.

The command waits for PostgreSQL and Fineract readiness and verifies the
Fineract source revision before returning. To use Compose instead:

```bash
docker compose -f docker-compose-veris.yml up -d
```

## Inspect and attest

```bash
python3 scripts/veris-fineract-env.py status
python3 scripts/veris-fineract-env.py attest
python3 scripts/veris-fineract-env.py attest \
  --client-external-id veris-0123456789abcdef0123456789abcdef
```

The optional client attestation queries PostgreSQL as the environment operator
and reports per-client native and datatable row counts. This is separate from
the agent interface: investigation agents receive Fineract REST tools and no
database credential or SQL tool.

## Reset or stop

```bash
python3 scripts/veris-fineract-env.py reset
python3 scripts/veris-fineract-env.py down
```

Resetting creates a fresh database. Named runtimes and alternate loopback ports
allow parallel isolated runs:

```bash
python3 scripts/veris-fineract-env.py --name case-0001 up --port 18444
```

The environment inherits Fineract's documented development credentials for the
privileged seeder. The benchmark provisioner creates a separate ephemeral role
and user containing only `READ_CLIENT` and the three scenario-datatable read
permissions. Provider-backed agents receive only that restricted identity.
