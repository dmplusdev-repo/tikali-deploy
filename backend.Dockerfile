# Construction du backend Tikali (Spring Boot 4.2, Java 25).
# Ce Dockerfile vit dans le dépôt de déploiement ; le workflow le copie dans le
# contexte de build (clone de tikali-backend) avant de lancer docker buildx.
FROM maven:3.9-eclipse-temurin-25 AS build
WORKDIR /app
COPY pom.xml ./
COPY src src
# Les tests sont exécutés par la CI du dépôt backend (Testcontainers a besoin
# d'un démon Docker, absent du runner de build d'image) : on les ignore ici.
RUN mvn -B -ntp -DskipTests package

FROM eclipse-temurin:25-jre-alpine
# FFmpeg/FFprobe servent au réencodage des vidéos de stories.
RUN apk add --no-cache ffmpeg \
    && addgroup -S tikali \
    && adduser -S tikali -G tikali \
    && mkdir -p /app/data/storage /app/data/staging \
    && chown -R tikali:tikali /app/data

WORKDIR /app
COPY --from=build --chown=tikali:tikali /app/target/*.jar app.jar

USER tikali
EXPOSE 8080

# VPS partagé : la JVM ne prend qu'une partie de la limite du conteneur et
# s'arrête proprement en cas de dépassement mémoire.
ENV JAVA_OPTS="-XX:+UseContainerSupport -XX:InitialRAMPercentage=25 -XX:MaxRAMPercentage=65 -XX:+UseG1GC -XX:+MaxGCPauseMillis=200 -XX:+ExitOnOutOfMemoryError -Djava.security.egd=file:/dev/./urandom"

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=5 \
    CMD wget -qO- http://127.0.0.1:8080/actuator/health | grep -q '"status":"UP"' || exit 1

ENTRYPOINT ["sh", "-c", "exec java $JAVA_OPTS -jar app.jar"]
