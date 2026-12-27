import AppKit
let folder = URL(fileURLWithPath:CommandLine.arguments[1])
for base in [16,32,128,256,512] {
    for scale in [1,2] {
        let size = base * scale
        let image = NSBitmapImageRep(bitmapDataPlanes:nil,pixelsWide:size,pixelsHigh:size,bitsPerSample:8,samplesPerPixel:4,hasAlpha:true,isPlanar:false,colorSpaceName:.deviceRGB,bytesPerRow:0,bitsPerPixel:0)!
        let graphics = NSGraphicsContext(bitmapImageRep:image)!
        NSGraphicsContext.current = graphics
        let ctx = graphics.cgContext
        ctx.scaleBy(x:CGFloat(size)/1024,y:CGFloat(size)/1024)
        let tile = NSBezierPath(roundedRect:NSRect(x:78,y:78,width:868,height:868),xRadius:192,yRadius:192)
        NSGradient(starting:NSColor(srgbRed:0.11,green:0.23,blue:0.34,alpha:1),ending:NSColor(srgbRed:0.027,green:0.065,blue:0.135,alpha:1))!.draw(in:tile,angle:-75)
        ctx.setLineJoin(.round);ctx.setLineCap(.round);ctx.setLineWidth(84)
        ctx.setStrokeColor(NSColor.white.cgColor)
        ctx.move(to:CGPoint(x:243,y:323));ctx.addLine(to:CGPoint(x:424,y:700));ctx.addLine(to:CGPoint(x:486,y:576));ctx.strokePath()
        ctx.setStrokeColor(NSColor(srgbRed:0.21,green:0.89,blue:0.72,alpha:1).cgColor)
        ctx.move(to:CGPoint(x:467,y:440));ctx.addLine(to:CGPoint(x:564,y:320));ctx.addLine(to:CGPoint(x:779,y:701));ctx.strokePath()
        let name = "icon_\(base)x\(base)" + (scale == 2 ? "@2x" : "") + ".png"
        try image.representation(using:.png,properties:[:])!.write(to:folder.appendingPathComponent(name))
    }
}
