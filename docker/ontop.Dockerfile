# Ontop with the PostgreSQL driver (the official image has none) and our mapping, so app and mapping share one version.
# Files are prepared in a first stage because the Ontop image does not run as root and needs readable folders.
FROM busybox:1.37 AS files
ADD https://repo1.maven.org/maven2/org/postgresql/postgresql/42.7.7/postgresql-42.7.7.jar /out/opt/ontop/jdbc/
COPY ontology/plm.ttl ontology/plm.obda /out/cfg/
RUN chmod -R a+rX /out

FROM ontop/ontop:5.3.0
COPY --from=files /out/ /
ENV ONTOP_ONTOLOGY_FILE=/cfg/plm.ttl ONTOP_MAPPING_FILE=/cfg/plm.obda ONTOP_DB_DRIVER=org.postgresql.Driver
