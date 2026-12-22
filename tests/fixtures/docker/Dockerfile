FROM alpine:3.22
ARG PUBLIC_NAME
RUN --mount=type=secret,id=BUILD_TOKEN,env=BUILD_TOKEN echo "$PUBLIC_NAME ${#BUILD_TOKEN}" > /built.txt
CMD ["cat", "/built.txt"]
