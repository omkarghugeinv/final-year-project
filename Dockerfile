FROM nginx:stable-alpine
COPY index.html /etc/nginx/templates/index.html.template
ENV NGINX_ENVSUBST_OUTPUT_DIR=/usr/share/nginx/html
COPY workspace-nginx.conf /etc/nginx/conf.d/default.conf
COPY innovation.html /usr/share/nginx/html/innovation.html
