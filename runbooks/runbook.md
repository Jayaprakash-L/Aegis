# Missing Python dependency
When pip reports "No matching distribution found" or "Could not find a version that satisfies the requirement", verify the package name spelling on PyPI and pin a valid published version in requirements.txt or the workflow command.

# JVM out of memory
When a JVM throws OutOfMemoryError: Java heap space, raise -Xmx to at least 2048m in the launch configuration.

# Database connection refused
When integration tests fail with psycopg2.OperationalError or connection refused on port 5432, set DATABASE_URL to the CI service container host rather than localhost.