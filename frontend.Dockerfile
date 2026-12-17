# Construction du frontend Tikali (React 18 + Vite 5, PWA) puis service par nginx.
# Ce Dockerfile vit dans le dépôt de déploiement ; le workflow le copie dans le
# contexte de build (clone de tikali-frontend) avant de lancer docker buildx.
FROM node:22-alpine AS build
WORKDIR /app
COPY package*.json ./
RUN npm ci
COPY . .

# VITE_API_URL est figée au build (Vite). "/" signifie « même origine que le
# frontend » : nginx relaie alors /api/ vers le backend. On peut aussi pointer
# vers une API séparée (https://api.example.com) et renseigner CORS_ALLOWED_ORIGINS.
ARG VITE_API_URL=/
ARG VITE_WHATSAPP_PREFIXES=+241,+221
ENV VITE_API_URL=$VITE_API_URL \
    VITE_WHATSAPP_PREFIXES=$VITE_WHATSAPP_PREFIXES
RUN npm run build

FROM nginx:1.27-alpine
RUN rm -f /etc/nginx/conf.d/default.conf
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist/ /usr/share/nginx/html/

EXPOSE 80
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD wget -q --spider http://127.0.0.1/index.html || exit 1

CMD ["nginx", "-g", "daemon off;"]
