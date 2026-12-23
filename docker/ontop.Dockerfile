# Ontop with the PostgreSQL driver (the official image has none) and our mapping, so app and mapping share one version.
FROM ontop/ontop:5.3.0
ADD --chmod=644 https://repo1.maven.org/maven2/org/postgresql/postgresql/42.7.7/postgresql-42.7.7.jar /opt/ontop/jdbc/
COPY --chmod=644 ontology/plm.ttl ontology/plm.obda /cfg/
ENV ONTOP_ONTOLOGY_FILE=/cfg/plm.ttl ONTOP_MAPPING_FILE=/cfg/plm.obda ONTOP_DB_DRIVER=org.postgresql.Driver
