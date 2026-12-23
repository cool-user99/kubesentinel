# --- Étape 1 : build — compile l'application Angular (Node n'est utile qu'ici)
FROM node:22.23.4-alpine AS builder
WORKDIR /build
# Copier d'abord les manifestes : la couche npm ci reste en cache tant qu'ils ne changent pas
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
RUN npm run build

# --- Étape 2 : runtime — nginx non-root (UID 101) qui sert les fichiers statiques
FROM nginxinc/nginx-unprivileged:1.30.6-alpine3.24
# Correctifs Alpine publiés après la construction de l'image de base (root requis, USER 101 plus bas)
# nginx est épinglé en exact dans /etc/apk/world par l'image de base : apk upgrade seul l'ignore.
# On retire d'abord les modules nginx non utilisés (geoip/image-filter/njs/xslt, absents de nginx.conf)
# pour lever leur dépendance sur cette version exacte, puis on force nginx à sa dernière version corrigée.
USER 0
RUN apk update \
 && apk del nginx-module-geoip nginx-module-image-filter nginx-module-njs nginx-module-xslt \
 && apk add --no-cache --upgrade "nginx>=1.30.7" \
 && apk upgrade --no-cache
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /build/dist/frontend/browser /usr/share/nginx/html
USER 101
EXPOSE 8080
