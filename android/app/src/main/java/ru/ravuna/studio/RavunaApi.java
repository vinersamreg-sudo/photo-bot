package ru.ravuna.studio;

import android.content.*;
import android.graphics.*;
import android.net.Uri;
import android.provider.MediaStore;
import android.util.Base64;
import org.json.*;
import javax.net.ssl.HttpsURLConnection;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import java.security.KeyStore;
import javax.crypto.*;
import javax.crypto.spec.GCMParameterSpec;
import java.io.*;
import java.net.URL;
import java.nio.charset.StandardCharsets;

final class RavunaApi {
    static final class Notice extends IOException {
        Notice(String text){super(text);}
    }
    private final Context app;
    private final SharedPreferences prefs;
    private static final String BASE="https://ravuna.ru/api/android/v1/";
    RavunaApi(Context context){
        app=context.getApplicationContext();
        prefs=app.getSharedPreferences("studio",Context.MODE_PRIVATE);
        prefs.edit().remove("session").apply();
    }
    boolean signedIn(){return prefs.contains("sealed");}
    void forget(){prefs.edit().remove("sealed").remove("iv").apply();}
    private SecretKey deviceKey() throws Exception {
        String alias="ravuna.closed";
        KeyStore ks=KeyStore.getInstance("AndroidKeyStore");ks.load(null);
        if(ks.containsAlias(alias))return (SecretKey)ks.getKey(alias,null);
        KeyGenerator g=KeyGenerator.getInstance("AES","AndroidKeyStore");
        g.init(new KeyGenParameterSpec.Builder(alias,KeyProperties.PURPOSE_ENCRYPT|KeyProperties.PURPOSE_DECRYPT)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256).build());
        return g.generateKey();
    }
    private String session() throws Exception {
        try {
            Cipher c=Cipher.getInstance("AES/GCM/NoPadding");
            c.init(Cipher.DECRYPT_MODE,deviceKey(),new GCMParameterSpec(128,
                Base64.decode(prefs.getString("iv",""),Base64.NO_WRAP)));
            return new String(c.doFinal(Base64.decode(prefs.getString("sealed",""),Base64.NO_WRAP)),StandardCharsets.UTF_8);
        }catch(Exception e){forget();throw new Notice("Войдите заново.");}
    }
    static JSONObject body(String... pairs) {
        JSONObject data=new JSONObject();
        try {for(int i=0;i<pairs.length;i+=2)data.put(pairs[i],pairs[i+1]);}
        catch(JSONException e){throw new IllegalArgumentException();}
        return data;
    }
    void signIn(boolean register,String login,String password,String invite) throws Exception {
        JSONObject data=body("login",login,"password",password);
        if(register)data.put("invite",invite);
        String token=call(register?"register":"login",data).getString("session");
        if(!token.matches("[a-f0-9]{64}"))throw new IOException();
        Cipher c=Cipher.getInstance("AES/GCM/NoPadding");
        c.init(Cipher.ENCRYPT_MODE,deviceKey());
        prefs.edit().putString("iv",Base64.encodeToString(c.getIV(),Base64.NO_WRAP))
            .putString("sealed",Base64.encodeToString(c.doFinal(token.getBytes(StandardCharsets.UTF_8)),Base64.NO_WRAP)).apply();
    }

    private HttpsURLConnection connect(String path,JSONObject request) throws Exception {
        HttpsURLConnection c=(HttpsURLConnection)new URL(BASE+path).openConnection();
        c.setConnectTimeout(12000);
        c.setReadTimeout(path.equals("photo")?190000:45000);
        c.setInstanceFollowRedirects(false);
        c.setRequestMethod("POST");c.setDoOutput(true);c.setUseCaches(false);
        c.setRequestProperty("Content-Type","application/json");
        if(signedIn())c.setRequestProperty("Authorization","Bearer "+session());
        try{
            byte[] raw=request.toString().getBytes(StandardCharsets.UTF_8);
            c.setFixedLengthStreamingMode(raw.length);
            try(OutputStream out=c.getOutputStream()){out.write(raw);}
            int status=c.getResponseCode();
            if(status==401)forget();
            if(status!=200){
                if(c.getContentType()!=null && c.getContentType().startsWith("application/json") && c.getErrorStream()!=null){
                    throw new Notice(json(c.getErrorStream()).optString("error","Запрос не выполнен."));
                }
                throw new Notice("Сервер студии недоступен. Попробуйте позже.");
            }
            return c;
        }catch(Exception e){c.disconnect();throw e;}
    }

    private static JSONObject json(InputStream stream) throws Exception {
        try(InputStream in=stream; ByteArrayOutputStream out=new ByteArrayOutputStream()){
            byte[] buf=new byte[4096];int n;
            while((n=in.read(buf))!=-1){
                if(out.size()+n>256*1024)throw new IOException();
                out.write(buf,0,n);
            }
            return new JSONObject(out.toString("UTF-8"));
        }
    }

    JSONObject call(String path,JSONObject data) throws Exception {
        HttpsURLConnection c=connect(path,data);
        try{
            if(!"application/json".equals(c.getContentType().split(";")[0]))throw new IOException();
            return json(c.getInputStream());
        }finally{c.disconnect();}
    }

    Bitmap decode(Uri uri,int limit) throws IOException {
        return ImageDecoder.decodeBitmap(ImageDecoder.createSource(app.getContentResolver(),uri),(decoder,info,src)->{
            int w=info.getSize().getWidth(), h=info.getSize().getHeight();
            double f=Math.min(1.0,limit/(double)Math.max(w,h));
            decoder.setTargetSize(Math.max(1,(int)(w*f)),Math.max(1,(int)(h*f)));
            decoder.setAllocator(ImageDecoder.ALLOCATOR_SOFTWARE);
            decoder.setTargetColorSpace(ColorSpace.get(ColorSpace.Named.SRGB));
        });
    }

    void attach(JSONObject data,Uri uri) throws Exception {
        Bitmap source=decode(uri,3072);
        try(ByteArrayOutputStream out=new ByteArrayOutputStream()){
            if(!source.compress(Bitmap.CompressFormat.JPEG,93,out) || out.size()>10*1024*1024)
                throw new Notice("Выберите снимок меньшего размера.");
            data.put("photo",Base64.encodeToString(out.toByteArray(),Base64.NO_WRAP));
        }finally{source.recycle();}
    }

    Bitmap preview(String path,JSONObject data) throws Exception {
        HttpsURLConnection c=connect(path,data);
        try(InputStream in=c.getInputStream()){
            if(!c.getContentType().startsWith("image/"))throw new IOException();
            Bitmap b=BitmapFactory.decodeStream(in);
            if(b==null)throw new IOException();
            return b;
        }finally{c.disconnect();}
    }

    String save(String path,String id) throws Exception {
        JSONObject data=body("id",id);
        HttpsURLConnection c=connect(path,data);
        ContentResolver resolver=app.getContentResolver();
        Uri pending=null;
        boolean video=path.equals("mp4");
        try{
            String mime=c.getContentType();
            if(video?!"video/mp4".equals(mime):!mime.matches("image/(jpeg|png|webp)")) throw new IOException();
            long expected=c.getContentLengthLong();
            if(expected<=0 || expected>64L*1024*1024)throw new IOException();
            ContentValues entry=new ContentValues();
            entry.put(MediaStore.MediaColumns.DISPLAY_NAME,"Ravuna_"+System.currentTimeMillis()+"."+mime.split("/")[1]);
            entry.put(MediaStore.MediaColumns.RELATIVE_PATH,video?"Movies/Ravuna":"Pictures/Ravuna");
            entry.put(MediaStore.MediaColumns.IS_PENDING,1);
            entry.put(MediaStore.MediaColumns.MIME_TYPE,mime);
            pending=resolver.insert(video?MediaStore.Video.Media.EXTERNAL_CONTENT_URI:
                    MediaStore.Images.Media.EXTERNAL_CONTENT_URI,entry);
            if(pending==null)throw new IOException();
            try(InputStream in=c.getInputStream();OutputStream out=resolver.openOutputStream(pending)){
                byte[] buf=new byte[32768];int n;long size=0;
                while((n=in.read(buf))!=-1){
                    size+=n;if(size>expected)throw new IOException();
                    out.write(buf,0,n);
                }
                if(size!=expected)throw new IOException();
            }
            entry.clear();entry.put(MediaStore.MediaColumns.IS_PENDING,0);
            if(resolver.update(pending,entry,null,null)!=1)throw new IOException();
            pending=null;
        }finally{
            c.disconnect();
            if(pending!=null)resolver.delete(pending,null,null);
        }
        if(video)try{call("received",data);}catch(Exception e){
            return "Ролик сохранён. Не удалось подтвердить доставку серверу.";
        }
        return "Сохранено в альбом Ravuna";
    }
}
