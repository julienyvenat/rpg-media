# Fixture audio

silence.mp3 : 0,2 seconde de silence mono, généré localement par FFmpeg :

```sh
ffmpeg -hide_banner -loglevel error -f lavfi -i anullsrc=r=24000:cl=mono -t 0.2 -c:a libmp3lame silence.mp3
```

Les tests lisent le fichier commité ; FFmpeg n'est pas nécessaire en CI.
Aucun enregistrement humain ni audio fournisseur réel.
